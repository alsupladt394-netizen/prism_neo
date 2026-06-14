from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
import httpx


CURRENCY_ASSET_TYPE = "CURRENCY"
TICKET_ASSET_TYPE = "TICKET"
PASS_ASSET_TYPE = "PASS"
PAID_CURRENCY_ASSET_ID = 10001
FREE_CURRENCY_ASSET_ID = 10002
MONTHLY_PASS_ASSET_ID = 10001
DAILY_REFRESH_HOUR = 4


class PrismError(Exception):
    def __init__(self, message: str, code: str = "PRISM_ERROR"):
        super().__init__(message)
        self.message = message
        self.code = code


def _json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return json.loads(value)
    return value


def _now() -> datetime:
    return datetime.now()


def _as_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    if parsed.tzinfo:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def _future_dt(duration_ms: Any) -> datetime | None:
    if not duration_ms:
        return None
    duration = float(duration_ms)
    if duration <= 0:
        return None
    return _now() + timedelta(milliseconds=duration)


def _same_dt(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return left.replace(tzinfo=None) == right.replace(tzinfo=None)


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row else None


def _rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


@dataclass
class BillingRule:
    id: int
    name: str
    priority: int
    condition: dict[str, Any]
    pricing: dict[str, Any]
    threshold: int = 0


class BillingEngine:
    def __init__(self, rules: list[BillingRule]):
        self.rules = sorted(rules, key=lambda item: item.priority, reverse=True)

    @staticmethod
    def generate_key(rule_id: int, anchor: int) -> str:
        return f"{rule_id}_{anchor}"

    def get_involved_keys(self, start: datetime, end: datetime) -> list[dict[str, int]]:
        keys: dict[str, dict[str, int]] = {}
        current = start
        while current < end:
            rule = self.find_best_rule(current)
            anchor = self._rule_anchor(current, rule)
            key = self.generate_key(rule.id, anchor)
            keys[key] = {"ruleId": rule.id, "anchorTimestamp": anchor}
            boundary = self._next_boundary(current, rule)
            current = min(boundary, end)
        return list(keys.values())

    def calculate(self, start: datetime, end: datetime, history: dict[str, int] | None = None) -> dict[str, Any]:
        history = dict(history or {})
        segments: list[dict[str, Any]] = []
        total_cost = 0
        current = start

        while current < end:
            rule = self.find_best_rule(current)
            anchor = self._rule_anchor(current, rule)
            key = self.generate_key(rule.id, anchor)
            boundary = self._next_boundary(current, rule)
            segment_end = min(boundary, end)
            duration_minutes = int((segment_end - current).total_seconds() // 60)

            if duration_minutes > 0:
                paid = int(history.get(key, 0))
                cost, capped = self._segment_cost(duration_minutes, rule.pricing, paid)
                segments.append(
                    {
                        "ruleId": rule.id,
                        "ruleName": rule.name,
                        "startTime": current,
                        "endTime": segment_end,
                        "durationMinutes": duration_minutes,
                        "cost": cost,
                        "alreadyPaid": paid,
                        "isCapped": capped,
                        "anchorTimestamp": anchor,
                        "debugKeyStr": key,
                    }
                )
                total_cost += cost
                history[key] = paid + cost
            current = segment_end

        return {"totalCost": total_cost, "startTime": start, "endTime": end, "segments": segments}

    def find_best_rule(self, date: datetime) -> BillingRule:
        current_minutes = date.hour * 60 + date.minute
        yesterday = date - timedelta(days=1)

        for rule in self.rules:
            cond = rule.condition
            date_range = cond.get("dateTimeRange")
            if date_range:
                if date_range["start"] <= date < date_range["end"]:
                    return rule
                continue

            time_range = cond.get("timeRange")
            if not time_range:
                continue

            start_minutes = self._parse_time(time_range["start"])
            end_minutes = self._parse_time(time_range["end"])
            is_full_day = start_minutes == end_minutes
            is_cross_day = start_minutes > end_minutes

            if self._date_match(date, rule):
                if is_full_day:
                    return rule
                if is_cross_day and current_minutes >= start_minutes:
                    return rule
                if not is_cross_day and start_minutes <= current_minutes < end_minutes:
                    return rule

            if is_cross_day and current_minutes < end_minutes and self._date_match(yesterday, rule):
                return rule

        raise PrismError(f"没有匹配当前时间的计费规则: {date.isoformat()}", "BILLING_RULE_NOT_FOUND")

    def _next_boundary(self, current: datetime, rule: BillingRule) -> datetime:
        cond = rule.condition
        if cond.get("dateTimeRange"):
            boundary = cond["dateTimeRange"]["end"]
        elif cond.get("timeRange"):
            boundary = self._parse_next_time(current, cond["timeRange"]["end"])
        else:
            raise PrismError(f"计费规则 {rule.id} 缺少时间条件")

        for candidate in self.rules:
            if candidate.id == rule.id:
                break
            higher_start = None
            candidate_cond = candidate.condition
            if candidate_cond.get("dateTimeRange"):
                higher_start = candidate_cond["dateTimeRange"]["start"]
            elif candidate_cond.get("timeRange"):
                possible = self._parse_next_time(current, candidate_cond["timeRange"]["start"])
                if self._date_match(possible, candidate):
                    higher_start = possible
            if higher_start and current < higher_start < boundary:
                boundary = higher_start
        return boundary

    def _rule_anchor(self, date: datetime, rule: BillingRule) -> int:
        cond = rule.condition
        if cond.get("dateTimeRange"):
            return int(cond["dateTimeRange"]["start"].timestamp() * 1000)
        time_range = cond.get("timeRange")
        if not time_range:
            raise PrismError(f"计费规则 {rule.id} 无法计算锚点")
        anchor = date.replace(hour=0, minute=0, second=0, microsecond=0)
        start_hour, start_min = [int(item) for item in time_range["start"].split(":")]
        anchor = anchor.replace(hour=start_hour, minute=start_min)
        if self._parse_time(time_range["start"]) > self._parse_time(time_range["end"]):
            current_value = date.hour * 60 + date.minute
            if current_value < self._parse_time(time_range["end"]):
                anchor -= timedelta(days=1)
        return int(anchor.timestamp() * 1000)

    def _date_match(self, date: datetime, rule: BillingRule) -> bool:
        match_date = rule.condition.get("matchDate") or {}
        specific_dates = match_date.get("specificDates")
        if specific_dates and date.strftime("%Y-%m-%d") not in specific_dates:
            return False
        weekdays = match_date.get("weekdays")
        if weekdays:
            prisma_weekday = (date.weekday() + 1) % 7
            if prisma_weekday not in weekdays:
                return False
        return True

    @staticmethod
    def _parse_time(text: str) -> int:
        hour, minute = [int(item) for item in text.split(":")]
        return hour * 60 + minute

    @staticmethod
    def _parse_next_time(current: datetime, text: str) -> datetime:
        hour, minute = [int(item) for item in text.split(":")]
        result = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if result <= current:
            result += timedelta(days=1)
        return result

    @staticmethod
    def _segment_cost(minutes: int, pricing: dict[str, Any], paid: int) -> tuple[int, bool]:
        unit_minutes = int(pricing["unitMinutes"])
        unit_price = int(pricing["unitPrice"])
        price_cap = int(pricing["priceCap"])
        grace = int(pricing["roundGraceMinutes"])
        units = minutes // unit_minutes
        if minutes % unit_minutes > grace:
            units += 1
        raw_cost = units * unit_price
        theoretical_total = paid + raw_cost
        effective_total = min(theoretical_total, price_cap)
        final_cost = max(0, effective_total - paid)
        return final_cost, theoretical_total > price_cap


class PrismService:
    def __init__(self, database_url: str, door_config: dict[str, Any] | None = None, currency: str = "猫粮"):
        self.database_url = database_url
        self.door_config = door_config or {}
        self.currency = currency
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if not self.database_url:
            raise PrismError("请先在插件配置中填写 database_url。")
        if not self.pool:
            self.pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=5)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None

    async def _acquire(self):
        await self.connect()
        assert self.pool
        return self.pool.acquire()

    async def find_user(self, uid: str | int, conn: asyncpg.Connection | None = None) -> dict[str, Any] | None:
        owns_conn = conn is None
        if owns_conn:
            async with await self._acquire() as acquired:
                return await self.find_user(uid, acquired)

        if isinstance(uid, int):
            return _row(await conn.fetchrow('SELECT * FROM "User" WHERE id=$1', uid))

        uid_text = str(uid)
        if ":" in uid_text:
            bind_type, bind_id = uid_text.split(":", 1)
            return _row(
                await conn.fetchrow(
                    'SELECT u.* FROM "User" u JOIN "Bind" b ON b."userId"=u.id WHERE b.type=$1 AND b.bid=$2 LIMIT 1',
                    bind_type,
                    bind_id,
                )
            )
        if uid_text.isdigit():
            return _row(await conn.fetchrow('SELECT * FROM "User" WHERE id=$1', int(uid_text)))
        return None

    async def register(self, platform_id: str, register_present_id: int = 0) -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                exists = await self.find_user(f"QQ:{platform_id}", conn)
                if exists:
                    return {"user": exists, "created": False, "gift": None}
                user = _row(await conn.fetchrow('INSERT INTO "User" DEFAULT VALUES RETURNING *'))
                await conn.execute(
                    'INSERT INTO "Bind" (type, bid, "userId") VALUES ($1, $2, $3)',
                    "QQ",
                    platform_id,
                    user["id"],
                )
                gift = None
                if register_present_id:
                    gift = await self.upsert_present_by_id(user["id"], register_present_id, conn)
                return {"user": user, "created": True, "gift": gift}

    async def login(self, uid: str) -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                user = await self.find_user(uid, conn)
                if not user:
                    raise PrismError("用户不存在，请先注册。", "USER_NOT_FOUND")
                if await self.active_session(uid, conn):
                    raise PrismError("用户已经登录。", "USER_ALREADY_LOGGED_IN")
                engine = await self.billing_engine(conn)
                rule = engine.find_best_rule(_now())
                wallet = await self.wallet(uid, False, conn)
                if wallet["total"]["available"] < getattr(rule, "threshold", 0):
                    raise PrismError("用户余额不足。", "INSUFFICIENT_BALANCE_FOR_LOGIN")
                return _row(await conn.fetchrow('INSERT INTO "Session" ("userId") VALUES ($1) RETURNING *', user["id"]))

    async def logout(self, uid: str) -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                preview = await self.billing(uid, conn)
                wallet_before = preview["wallet"]
                session = preview["session"]
                billing = preview["billing"]
                discount = preview.get("discount")
                cost = session.get("costOverwrite")
                if cost is None:
                    cost = discount["finalCost"] if discount else billing["totalCost"]
                cost = int(cost)

                if cost > 0:
                    await self.deduct_wallet(str(session["userId"]), cost, "会话结算: SESSION_SETTLEMENT", conn)
                if discount and discount.get("consumedAssets"):
                    await self.delete_user_assets(str(session["userId"]), discount["consumedAssets"], conn)

                for segment in billing["segments"]:
                    await conn.execute(
                        'INSERT INTO "BillingRecord" ("userId","ruleId","ruleStartTimeStamp",cost,"billingStart","billingEnd","durationMin") '
                        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
                        session["userId"],
                        segment["ruleId"],
                        segment["anchorTimestamp"],
                        segment["cost"],
                        segment["startTime"],
                        segment["endTime"],
                        segment["durationMinutes"],
                    )
                closed = _row(
                    await conn.fetchrow(
                        'UPDATE "Session" SET "closedAt"=$1, "isActive"=NULL, "billingCost"=$2, "finalCost"=$3 WHERE id=$4 RETURNING *',
                        _now(),
                        billing["totalCost"],
                        cost,
                        session["id"],
                    )
                )
                preview["session"] = closed
                preview["wallet"] = wallet_before
                preview["walletBefore"] = wallet_before
                preview["walletAfter"] = await self.wallet(str(session["userId"]), True, conn)
                return preview

    async def billing(self, uid: str, conn: asyncpg.Connection | None = None) -> dict[str, Any]:
        owns_conn = conn is None
        if owns_conn:
            async with await self._acquire() as acquired:
                return await self.billing(uid, acquired)

        session = await self.active_session(uid, conn)
        if not session:
            raise PrismError("用户未登录。", "USER_NOT_LOGGED_IN")
        engine = await self.billing_engine(conn)
        end = session.get("closedAt") or _now()
        keys = engine.get_involved_keys(session["createdAt"], end)
        history = await self.billing_history(session["userId"], keys, conn)
        result = engine.calculate(session["createdAt"], end, history)
        wallet = await self.wallet(uid, True, conn)

        tickets = [
            asset for asset in wallet["tickets"].get("details", {}).get("available", [])
            if asset.get("asset", {}).get("billingEffect")
        ]
        monthly_pass = any(
            asset.get("assetDefId") == MONTHLY_PASS_ASSET_ID and asset.get("assetType") == PASS_ASSET_TYPE
            for asset in wallet["passes"].get("details", {}).get("available", [])
        )
        if monthly_pass:
            business_day_start = self.business_day_start(session["createdAt"])
            if 1 <= business_day_start.isoweekday() <= 5:
                previous_count = await conn.fetchval(
                    'SELECT count(*) FROM "Session" WHERE "userId"=$1 AND "createdAt">=$2 AND id<>$3 AND id<$3',
                    session["userId"],
                    business_day_start,
                    session["id"],
                )
                if previous_count == 0:
                    tickets.append(
                        {
                            "id": 0,
                            "count": 1,
                            "asset": {
                                "name": f"YGPass 工作日减免 {business_day_start.month}月{business_day_start.day}日",
                                "billingEffect": {
                                    "type": "FIXED_OFF",
                                    "value": 4,
                                    "priority": 101,
                                    "consume": False,
                                    "stackable": False,
                                    "condition": {"minCost": 4},
                                },
                            },
                        }
                    )

        response = {"session": session, "billing": result, "wallet": wallet}
        if tickets:
            response["discount"] = self.apply_discounts(result, tickets)
        return response

    async def history(self, uid: str, limit: int = 5) -> list[dict[str, Any]]:
        async with await self._acquire() as conn:
            user = await self.find_user(uid, conn)
            if not user:
                raise PrismError("用户不存在。", "USER_NOT_FOUND")
            return _rows(
                await conn.fetch(
                    'SELECT * FROM "Session" WHERE "userId"=$1 ORDER BY "createdAt" DESC LIMIT $2',
                    user["id"],
                    limit,
                )
            )

    async def active_session(self, uid: str, conn: asyncpg.Connection) -> dict[str, Any] | None:
        user = await self.find_user(uid, conn)
        if not user:
            return None
        return _row(await conn.fetchrow('SELECT * FROM "Session" WHERE "userId"=$1 AND "isActive"=true LIMIT 1', user["id"]))

    async def logged_in_users(self) -> list[dict[str, Any]]:
        async with await self._acquire() as conn:
            users = _rows(
                await conn.fetch(
                    'SELECT DISTINCT u.* FROM "User" u JOIN "Session" s ON s."userId"=u.id WHERE s."isActive"=true ORDER BY u.id'
                )
            )
            for user in users:
                user["binds"] = _rows(await conn.fetch('SELECT * FROM "Bind" WHERE "userId"=$1', user["id"]))
                user["sessions"] = _rows(
                    await conn.fetch('SELECT * FROM "Session" WHERE "userId"=$1 AND "isActive"=true', user["id"])
                )
            return users

    async def wallet(self, uid: str, details: bool = False, conn: asyncpg.Connection | None = None) -> dict[str, Any]:
        owns_conn = conn is None
        if owns_conn:
            async with await self._acquire() as acquired:
                return await self.wallet(uid, details, acquired)

        user = await self.find_user(uid, conn)
        if not user:
            raise PrismError("用户不存在。", "USER_NOT_FOUND")
        assets = await self.user_assets(uid, True, conn, [CURRENCY_ASSET_TYPE, TICKET_ASSET_TYPE, PASS_ASSET_TYPE])
        paid = [a for a in assets if a["assetDefId"] == PAID_CURRENCY_ASSET_ID and a["assetType"] == CURRENCY_ASSET_TYPE]
        free = [a for a in assets if a["assetDefId"] == FREE_CURRENCY_ASSET_ID and a["assetType"] == CURRENCY_ASSET_TYPE]
        tickets = [a for a in assets if a["assetType"] == TICKET_ASSET_TYPE]
        passes = [a for a in assets if a["assetType"] == PASS_ASSET_TYPE]

        def available(asset: dict[str, Any]) -> bool:
            now = _now()
            return (asset.get("activeAt") is None or asset["activeAt"] <= now) and (
                asset.get("expireAt") is None or asset["expireAt"] > now
            )

        free_available = [a for a in free if available(a)]
        ticket_available = [a for a in tickets if available(a)]
        pass_available = [a for a in passes if available(a)]
        paid_amount = sum(float(a["count"]) for a in paid)
        free_available_amount = sum(float(a["count"]) for a in free_available)
        free_total_amount = sum(float(a["count"]) for a in free)
        wallet = {
            "total": {"available": paid_amount + free_available_amount, "all": paid_amount + free_total_amount},
            "paid": {"available": paid_amount, "all": paid_amount},
            "free": {"available": free_available_amount, "all": free_total_amount},
            "tickets": {"available": len(ticket_available), "all": len(tickets)},
            "passes": {"available": len(pass_available), "all": len(passes)},
        }
        if details:
            sort_key = lambda a: a.get("expireAt") or datetime.max
            wallet["paid"]["details"] = {"available": sorted(paid, key=sort_key), "unavailable": []}
            wallet["free"]["details"] = {
                "available": sorted(free_available, key=sort_key),
                "unavailable": [a for a in free if not available(a)],
            }
            wallet["tickets"]["details"] = {
                "available": sorted(ticket_available, key=sort_key),
                "unavailable": [a for a in tickets if not available(a)],
            }
            wallet["passes"]["details"] = {
                "available": sorted(pass_available, key=sort_key),
                "unavailable": [a for a in passes if not available(a)],
            }
        return wallet

    async def user_assets(
        self,
        uid: str,
        with_asset: bool = True,
        conn: asyncpg.Connection | None = None,
        asset_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        owns_conn = conn is None
        if owns_conn:
            async with await self._acquire() as acquired:
                return await self.user_assets(uid, with_asset, acquired, asset_types)

        user = await self.find_user(uid, conn)
        if not user:
            raise PrismError("用户不存在。", "USER_NOT_FOUND")
        if asset_types:
            rows = await conn.fetch(
                'SELECT ua.*, row_to_json(a.*) AS asset FROM "UserAsset" ua '
                'LEFT JOIN "Asset" a ON a.id=ua."assetId" WHERE ua."userId"=$1 AND ua."assetType"=ANY($2::text[]) ORDER BY ua.id',
                user["id"],
                asset_types,
            )
        else:
            rows = await conn.fetch(
                'SELECT ua.*, row_to_json(a.*) AS asset FROM "UserAsset" ua '
                'LEFT JOIN "Asset" a ON a.id=ua."assetId" WHERE ua."userId"=$1 ORDER BY ua.id',
                user["id"],
            )
        result = _rows(rows)
        for item in result:
            item["asset"] = _json(item.get("asset")) or {}
            if item["asset"].get("billingEffect"):
                item["asset"]["billingEffect"] = _json(item["asset"]["billingEffect"])
        return result

    async def add_paid_currency(self, uid: str, amount: float, comment: str = "admin add") -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                user = await self.find_user(uid, conn)
                if not user:
                    raise PrismError("用户不存在。", "USER_NOT_FOUND")
                wallet = await self.wallet(uid, False, conn)
                asset = await self.ensure_currency_asset(conn)
                existing = _row(
                    await conn.fetchrow(
                        'SELECT * FROM "UserAsset" WHERE "userId"=$1 AND "assetId"=$2 AND "assetDefId"=$3 '
                        'AND "assetType"=$4 AND "activeAt" IS NULL AND "expireAt" IS NULL LIMIT 1',
                        user["id"],
                        asset["id"],
                        PAID_CURRENCY_ASSET_ID,
                        CURRENCY_ASSET_TYPE,
                    )
                )
                if existing:
                    updated = _row(
                        await conn.fetchrow(
                            'UPDATE "UserAsset" SET count=count+$1 WHERE id=$2 RETURNING *',
                            amount,
                            existing["id"],
                        )
                    )
                    await self.log_asset_change(conn, updated, existing["count"], "UPDATE", comment)
                    changed = updated
                else:
                    changed = _row(
                        await conn.fetchrow(
                            'INSERT INTO "UserAsset" ("userId","assetDefId","assetType","assetId",count) '
                            "VALUES ($1,$2,$3,$4,$5) RETURNING *",
                            user["id"],
                            PAID_CURRENCY_ASSET_ID,
                            CURRENCY_ASSET_TYPE,
                            asset["id"],
                            amount,
                        )
                    )
                    await self.log_asset_change(conn, changed, 0, "CREATE", comment)
                final_wallet = await self.wallet(uid, False, conn)
                return {
                    "originalBalance": wallet["total"]["available"],
                    "finalBalance": final_wallet["total"]["available"],
                    "amount": amount,
                    "changedRows": [changed],
                }

    async def charge_wallet(self, uid: str, amount: float, comment: str = "admin charge") -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                user = await self.find_user(uid, conn)
                if not user:
                    raise PrismError("用户不存在。", "USER_NOT_FOUND")
                wallet = await self.wallet(uid, False, conn)
                await self.deduct_wallet(uid, amount, comment, conn)
                final_wallet = await self.wallet(uid, False, conn)
                return {
                    "originalBalance": wallet["total"]["available"],
                    "finalBalance": final_wallet["total"]["available"],
                    "amount": amount,
                }

    async def ensure_currency_asset(self, conn: asyncpg.Connection) -> dict[str, Any]:
        asset = _row(
            await conn.fetchrow(
                'SELECT * FROM "Asset" WHERE type=$1 AND "assetId"=$2 LIMIT 1',
                CURRENCY_ASSET_TYPE,
                PAID_CURRENCY_ASSET_ID,
            )
        )
        if asset:
            return asset
        return _row(
            await conn.fetchrow(
                'INSERT INTO "Asset" ("assetId",type,name,description,valid) VALUES ($1,$2,$3,$4,true) RETURNING *',
                PAID_CURRENCY_ASSET_ID,
                CURRENCY_ASSET_TYPE,
                self.currency,
                "AstrBot 插件自动创建的付费货币资产定义",
            )
        )

    async def deduct_wallet(self, uid: str, amount: float, comment: str, conn: asyncpg.Connection) -> None:
        wallet = await self.wallet(uid, True, conn)
        if wallet["total"]["available"] < amount:
            raise PrismError(f"余额不足，需要 {amount}，可用 {wallet['total']['available']}。", "INSUFFICIENT_BALANCE")
        remaining = amount
        candidates = wallet["free"]["details"]["available"] + wallet["paid"]["details"]["available"]
        for asset in candidates:
            if remaining <= 0:
                break
            deduct = min(float(asset["count"]), remaining)
            new_count = float(asset["count"]) - deduct
            if new_count <= 0:
                await conn.execute('DELETE FROM "UserAsset" WHERE id=$1', asset["id"])
                changed = dict(asset)
                changed["count"] = 0
                await self.log_asset_change(conn, changed, asset["count"], "DELETE", comment)
            else:
                updated = _row(await conn.fetchrow('UPDATE "UserAsset" SET count=$1 WHERE id=$2 RETURNING *', new_count, asset["id"]))
                await self.log_asset_change(conn, updated, asset["count"], "UPDATE", comment)
            remaining -= deduct

    async def delete_user_assets(self, uid: str, ids: list[int], conn: asyncpg.Connection) -> None:
        if not ids:
            return
        assets = [asset for asset in await self.user_assets(uid, False, conn) if asset["id"] in ids]
        for asset in assets:
            await conn.execute('DELETE FROM "UserAsset" WHERE id=$1', asset["id"])
            changed = dict(asset)
            changed["count"] = 0
            await self.log_asset_change(conn, changed, asset["count"], "DELETE", "deleteUserAssets Function")

    async def log_asset_change(
        self,
        conn: asyncpg.Connection,
        asset: dict[str, Any],
        original_count: float,
        action: str,
        comment: str,
    ) -> None:
        await conn.execute(
            'INSERT INTO "UserAssetLog" ("userId","userAssetId","assetId","assetType","changeAmount","countBefore","countAfter","expireAtBefore","expireAtAfter",action,comment) '
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            asset["userId"],
            asset.get("id"),
            asset["assetDefId"],
            asset["assetType"],
            int(float(asset["count"]) - float(original_count)),
            int(float(original_count)),
            int(float(asset["count"])),
            None,
            asset.get("expireAt"),
            action,
            comment,
        )

    async def billing_engine(self, conn: asyncpg.Connection) -> BillingEngine:
        rows = _rows(await conn.fetch('SELECT * FROM "BillingRule" WHERE available=true'))
        rules: list[BillingRule] = []
        for row in rows:
            time_range = _json(row["timeRange"])
            match_date = _json(row["matchDate"]) or {}
            pricing = _json(row["pricing"]) or {}
            condition = {"priority": row["priority"], "matchDate": match_date}
            if time_range and time_range.get("isDateTimeRange"):
                condition["dateTimeRange"] = {"start": _as_dt(time_range["start"]), "end": _as_dt(time_range["end"])}
            else:
                condition["timeRange"] = time_range
            rules.append(BillingRule(row["id"], row["name"], row["priority"], condition, pricing))
        return BillingEngine(rules)

    async def billing_history(self, user_id: int, keys: list[dict[str, int]], conn: asyncpg.Connection) -> dict[str, int]:
        if not keys:
            return {}
        conditions = []
        params: list[Any] = [user_id]
        for key in keys:
            params.extend([key["ruleId"], key["anchorTimestamp"]])
            rule_pos = len(params) - 1
            anchor_pos = len(params)
            conditions.append(f'("ruleId"=${rule_pos} AND "ruleStartTimeStamp"=${anchor_pos})')
        rows = _rows(
            await conn.fetch(
                f'SELECT "ruleId","ruleStartTimeStamp",cost FROM "BillingRecord" WHERE "userId"=$1 AND ({" OR ".join(conditions)})',
                *params,
            )
        )
        history: dict[str, int] = {}
        for row in rows:
            key = BillingEngine.generate_key(row["ruleId"], int(row["ruleStartTimeStamp"]))
            history[key] = history.get(key, 0) + int(row["cost"])
        return history

    def apply_discounts(self, raw_billing: dict[str, Any], user_assets: list[dict[str, Any]]) -> dict[str, Any]:
        candidates = []
        for user_asset in user_assets:
            effect = user_asset.get("asset", {}).get("billingEffect")
            if effect and float(user_asset.get("count", 0)) > 0:
                candidates.append({"id": user_asset["id"], "name": user_asset["asset"]["name"], "config": effect})
        candidates.sort(key=lambda item: item["config"].get("priority", 0), reverse=True)
        segments = [
            {
                "ruleId": segment["ruleId"],
                "durationMinutes": segment["durationMinutes"],
                "originalCost": segment["cost"],
                "remainingCost": segment["cost"],
            }
            for segment in raw_billing["segments"]
        ]
        consumed_assets: list[int] = []
        logs: list[dict[str, Any]] = []
        total_saved = 0
        for candidate in candidates:
            config = candidate["config"]
            target_segments = [
                segment
                for segment in segments
                if segment["remainingCost"] > 0
                and (
                    not config.get("condition", {}).get("matchRuleIds")
                    or segment["ruleId"] in config.get("condition", {}).get("matchRuleIds", [])
                )
            ]
            if not target_segments:
                continue
            eligible_cost = sum(segment["remainingCost"] for segment in target_segments)
            if config.get("condition", {}).get("minCost") and eligible_cost < config["condition"]["minCost"]:
                continue
            if config["type"] == "FIXED_OFF":
                planned_saved = min(eligible_cost, config["value"])
            elif config["type"] == "RATE":
                discount_raw = eligible_cost * (1 - config["value"])
                planned_saved = min(discount_raw, config["maxDiscountAmount"]) if config.get("maxDiscountAmount") else discount_raw
            else:
                planned_saved = 0
            if planned_saved <= 0:
                continue
            remaining = planned_saved
            breakdown = []
            for segment in target_segments:
                if remaining <= 0:
                    break
                deduct = min(segment["remainingCost"], remaining)
                segment["remainingCost"] -= deduct
                remaining -= deduct
                record = next((item for item in breakdown if item["ruleId"] == segment["ruleId"]), None)
                if record:
                    record["saved"] += deduct
                else:
                    breakdown.append({"ruleId": segment["ruleId"], "saved": deduct})
            total_saved += planned_saved
            logs.append(
                {
                    "asset": candidate["name"],
                    "assetId": candidate["id"],
                    "saved": planned_saved,
                    "type": config["type"],
                    "breakdown": breakdown,
                }
            )
            if config.get("consume"):
                consumed_assets.append(candidate["id"])
            if not config.get("stackable"):
                break
        return {
            "finalCost": int(max(0, raw_billing["totalCost"] - total_saved)),
            "consumedAssets": consumed_assets,
            "appliedLogs": logs,
            "originalCost": raw_billing["totalCost"],
        }

    async def upsert_present_by_id(self, uid: str | int, present_id: int, conn: asyncpg.Connection | None = None) -> Any:
        owns_conn = conn is None
        if owns_conn:
            async with await self._acquire() as acquired:
                async with acquired.transaction():
                    return await self.upsert_present_by_id(uid, present_id, acquired)
        user = await self.find_user(uid, conn)
        if not user:
            raise PrismError("用户不存在。", "USER_NOT_FOUND")
        present = _row(await conn.fetchrow('SELECT * FROM "Present" WHERE id=$1', present_id))
        if not present:
            raise PrismError("注册礼包不存在。", "ASSET_NOT_FOUND")
        return await self._upsert_present(conn, user, present, f"present:{present_id}")

    async def redeem(self, uid: str | int, code: str) -> dict[str, Any]:
        async with await self._acquire() as conn:
            async with conn.transaction():
                user = await self.find_user(uid, conn)
                if not user:
                    raise PrismError("用户不存在。", "USER_NOT_FOUND")
                redeem = _row(
                    await conn.fetchrow(
                        'SELECT r.*, row_to_json(p.*) AS present FROM "Redeem" r '
                        'JOIN "Present" p ON p.id=r."presentId" WHERE r.code=$1 FOR UPDATE OF r',
                        code,
                    )
                )
                if not redeem:
                    raise PrismError("兑换码不存在或已使用。", "REDEEM_CODE_NOT_FOUND_OR_USED")
                now = _now()
                active_at = _as_dt(redeem.get("activeAt"))
                expire_at = _as_dt(redeem.get("expireAt"))
                if active_at and active_at > now:
                    raise PrismError("兑换码尚未生效。", "REDEEM_NOT_ACTIVE")
                if expire_at and expire_at < now:
                    raise PrismError("兑换码已过期。", "REDEEM_EXPIRED")
                used_count = int(
                    await conn.fetchval('SELECT count(*) FROM "RedeemRecord" WHERE "redeemId"=$1', redeem["id"]) or 0
                )
                if used_count >= int(redeem.get("maxUseCount") or 1):
                    raise PrismError("兑换码已达到最大使用次数。", "REDEEM_CODE_LIMIT_EXCEEDED")
                present = _json(redeem["present"])
                assets = await self._upsert_present(conn, user, present, f"redeem:{code}")
                await conn.execute(
                    'INSERT INTO "RedeemRecord" ("userId","redeemId","presentId") VALUES ($1,$2,$3)',
                    user["id"],
                    redeem["id"],
                    redeem["presentId"],
                )
                return {"present": present, "assets": assets}

    async def _upsert_present(
        self,
        conn: asyncpg.Connection,
        user: dict[str, Any],
        present: dict[str, Any],
        comment_prefix: str,
    ) -> list[dict[str, Any]]:
        user_redeem_count = int(
            await conn.fetchval(
                'SELECT count(*) FROM "RedeemRecord" WHERE "userId"=$1 AND "presentId"=$2',
                user["id"],
                present["id"],
            )
            or 0
        )
        if present.get("oncePerUser") and user_redeem_count >= 1:
            raise PrismError("该礼物一个账号只能兑换一次。", "REDEEM_GIFT_ONCE_PER_USER")
        body = _json(present["body"]) or []
        changes = []
        for item in body:
            if item.get("oncePerUser") and user_redeem_count > 0:
                continue
            amount = float(item.get("count") or 1)
            if item.get("id"):
                asset = _row(await conn.fetchrow('SELECT * FROM "Asset" WHERE id=$1', int(item["id"])))
            else:
                asset = _row(
                    await conn.fetchrow(
                        'SELECT * FROM "Asset" WHERE "assetId"=$1 AND type=$2',
                        int(item["assetId"]),
                        str(item["assetType"]),
                    )
                )
            if not asset:
                continue
            changes.append(
                await self.add_asset_by_def(
                    user["id"],
                    asset,
                    amount,
                    item.get("comment") or comment_prefix,
                    conn,
                    item,
                )
            )
        return changes

    async def add_asset_by_def(
        self,
        uid: str | int,
        asset: dict[str, Any],
        amount: float,
        comment: str,
        conn: asyncpg.Connection,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        user = await self.find_user(uid, conn)
        if not user:
            raise PrismError("用户不存在。", "USER_NOT_FOUND")
        options = options or {}
        active_at = _as_dt(options.get("activeAt"))
        expire_at = _as_dt(options.get("expireAt")) or _future_dt(options.get("durationMs"))
        merge_strategy = str(options.get("mergeStrategy") or "STACK").upper()
        if merge_strategy == "EXTEND_TIME":
            duration_expire_at = _future_dt(options.get("durationMs"))
            if not duration_expire_at:
                raise PrismError("EXTEND_TIME 策略必须提供正数 durationMs。", "INVALID_DURATION_MS")
            existing = _row(
                await conn.fetchrow(
                    'SELECT * FROM "UserAsset" WHERE "userId"=$1 AND "assetId"=$2 AND "assetDefId"=$3 AND "assetType"=$4 '
                    'ORDER BY "expireAt" DESC NULLS LAST LIMIT 1',
                    user["id"],
                    asset["id"],
                    asset["assetId"],
                    asset["type"],
                )
            )
            if existing and existing["count"] > 0:
                base_time = existing.get("expireAt") if existing.get("expireAt") and existing["expireAt"] > _now() else _now()
                duration_ms = float(options["durationMs"])
                new_expire_at = base_time + timedelta(milliseconds=duration_ms)
                updated = _row(
                    await conn.fetchrow(
                        'UPDATE "UserAsset" SET count=1, "activeAt"=COALESCE("activeAt", $1), "expireAt"=$2 WHERE id=$3 RETURNING *',
                        _now(),
                        new_expire_at,
                        existing["id"],
                    )
                )
                await self.log_asset_change(conn, updated, existing["count"], "UPDATE", comment)
                return updated
            active_at = active_at or _now()
            expire_at = duration_expire_at
        existing = _row(
            await conn.fetchrow(
                'SELECT * FROM "UserAsset" WHERE "userId"=$1 AND "assetId"=$2 AND "assetDefId"=$3 AND "assetType"=$4 '
                'AND "activeAt" IS NOT DISTINCT FROM $5 AND "expireAt" IS NOT DISTINCT FROM $6 LIMIT 1',
                user["id"],
                asset["id"],
                asset["assetId"],
                asset["type"],
                active_at,
                expire_at,
            )
        )
        if existing:
            updated = _row(await conn.fetchrow('UPDATE "UserAsset" SET count=count+$1 WHERE id=$2 RETURNING *', amount, existing["id"]))
            await self.log_asset_change(conn, updated, existing["count"], "UPDATE", comment)
            return updated
        created = _row(
            await conn.fetchrow(
                'INSERT INTO "UserAsset" ("userId","assetDefId","assetType","assetId",count,"activeAt","expireAt") '
                'VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING *',
                user["id"],
                asset["assetId"],
                asset["type"],
                asset["id"],
                amount,
                active_at,
                expire_at,
            )
        )
        await self.log_asset_change(conn, created, 0, "CREATE", comment)
        return created

    async def lock_password(self, uid: str, need_login: bool = True) -> dict[str, Any]:
        async with await self._acquire() as conn:
            if need_login and not await self.active_session(uid, conn):
                raise PrismError("用户未登录。", "USER_NOT_LOGGED_IN")
        client_id = self.door_config.get("client_id")
        access_token = self.door_config.get("access_token")
        lock_id = int(self.door_config.get("main_lock_id") or 0)
        if not client_id or not access_token or not lock_id:
            raise PrismError("门锁配置不完整。")
        password = str(random.randint(0, 99999999)).zfill(8)
        now_ms = int(datetime.now().timestamp() * 1000)
        params = {
            "clientId": client_id,
            "accessToken": access_token,
            "date": now_ms,
            "lockId": lock_id,
            "keyboardPwd": password,
            "keyboardPwdName": f"uid:{uid}_random",
            "keyboardPwdType": 3,
            "startDate": now_ms,
            "endDate": now_ms + 180000,
            "addType": 2,
        }
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post("http://cnapi.sciener.com/v3/keyboardPwd/add", data=params)
            data = response.json()
        if data.get("errcode") not in (None, 0):
            raise PrismError(f"门锁密码创建失败: {data}")
        return {"password": password, "id": data.get("keyboardPwdId")}

    @staticmethod
    def business_day_start(date: datetime) -> datetime:
        start = date
        if start.hour < DAILY_REFRESH_HOUR:
            start -= timedelta(days=1)
        return start.replace(hour=DAILY_REFRESH_HOUR, minute=0, second=0, microsecond=0)
