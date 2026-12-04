import asyncio
import random
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    traffic_task = asyncio.create_task(traffic_generator())
    try:
        yield
    finally:
        traffic_task.cancel()
        try:
            await traffic_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Mini Wallet 2 Observability Demo", lifespan=lifespan)
metrics_registry = CollectorRegistry()
balances = {"alice": 5000.0, "bob": 2500.0, "charlie": 1200.0}
chaos_mode = "normal"

wallet_requests_total = Counter(
    "wallet_requests_total",
    "Total HTTP requests",
    ["endpoint", "status"],
    registry=metrics_registry,
)
wallet_transfers_total = Counter(
    "wallet_transfers_total",
    "Transfer outcomes",
    ["outcome"],
    registry=metrics_registry,
)
wallet_transfer_duration_seconds = Histogram(
    "wallet_transfer_duration_seconds",
    "Transfer processing duration in seconds",
    buckets=(0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.5),
    registry=metrics_registry,
)
wallet_inflight_transfers = Gauge(
    "wallet_inflight_transfers",
    "Number of transfers currently in flight",
    registry=metrics_registry,
)
wallet_balance = Gauge(
    "wallet_balance",
    "Current demo balance for each wallet account",
    ["user"],
    registry=metrics_registry,
)

for user, balance in balances.items():
    wallet_balance.labels(user=user).set(balance)


@app.get("/balance/{user}")
async def get_balance(user: str):
    if user not in balances:
        wallet_requests_total.labels(endpoint="/balance", status="400").inc()
        raise HTTPException(status_code=400, detail="Unknown user")

    wallet_requests_total.labels(endpoint="/balance", status="200").inc()
    return {"user": user, "balance": balances[user]}


@app.post("/transfer")
async def transfer(sender: str = "alice", receiver: str = "bob", amount: float = 50.0):
    wallet_inflight_transfers.inc()
    start = time.perf_counter()
    try:
        if chaos_mode == "slow":
            await asyncio.sleep(random.uniform(0.6, 1.8))
        else:
            await asyncio.sleep(random.uniform(0.5, 2.5))

        if chaos_mode == "outage" and random.random() < 0.65:
            wallet_transfers_total.labels(outcome="failed").inc()
            wallet_requests_total.labels(endpoint="/transfer", status="500").inc()
            raise HTTPException(status_code=500, detail="Payment rail unavailable")

        if amount > 1500 and random.random() < 0.7:
            wallet_transfers_total.labels(outcome="fraud_blocked").inc()
            wallet_requests_total.labels(endpoint="/transfer", status="400").inc()
            raise HTTPException(status_code=400, detail="Flagged by fraud check")

        if sender not in balances or receiver not in balances or sender == receiver:
            wallet_transfers_total.labels(outcome="failed").inc()
            wallet_requests_total.labels(endpoint="/transfer", status="400").inc()
            raise HTTPException(status_code=400, detail="Invalid accounts")

        if balances[sender] < amount:
            wallet_transfers_total.labels(outcome="insufficient_funds").inc()
            wallet_requests_total.labels(endpoint="/transfer", status="400").inc()
            raise HTTPException(status_code=400, detail="Insufficient funds")

        balances[sender] -= amount
        balances[receiver] += amount
        wallet_balance.labels(user=sender).set(balances[sender])
        wallet_balance.labels(user=receiver).set(balances[receiver])
        wallet_transfers_total.labels(outcome="success").inc()
        wallet_requests_total.labels(endpoint="/transfer", status="200").inc()
        return {
            "status": "ok",
            "sender": sender,
            "receiver": receiver,
            "amount": amount,
        }
    finally:
        wallet_transfer_duration_seconds.observe(time.perf_counter() - start)
        wallet_inflight_transfers.dec()


@app.post("/chaos")
async def set_chaos(mode: str = "normal"):
    if mode not in {"normal", "slow", "outage"}:
        raise HTTPException(status_code=400, detail="Use mode=normal, slow, or outage")

    global chaos_mode
    chaos_mode = mode
    return {"chaos_mode": chaos_mode}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(metrics_registry), media_type=CONTENT_TYPE_LATEST)


async def traffic_generator() -> None:
    await asyncio.sleep(1.5)
    import httpx

    users = ["alice", "bob", "charlie"]
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8002", timeout=10.0) as client:
        while True:
            try:
                if random.random() < 0.45:
                    await client.get(f"/balance/{random.choice(users)}")
                else:
                    sender, receiver = random.sample(users, 2)
                    amount = random.choice([25, 100, 300, 900, 2000])
                    await client.post(
                        "/transfer",
                        params={"sender": sender, "receiver": receiver, "amount": amount},
                    )
            except httpx.HTTPError:
                pass
            await asyncio.sleep(random.uniform(0.2, 0.6))
