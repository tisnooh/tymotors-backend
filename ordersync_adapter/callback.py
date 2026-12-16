"""Optional FastAPI callback installation for TYMotors pricing-backend.

Not installed automatically. Import from the reviewed backend integration module.
"""
import hashlib

from fastapi import HTTPException, Request

from .adapter import verify_callback


def install_callback(router, db, *, webhook_secret: str, environment: str = "test"):
    @router.post('/ordersync/callback', include_in_schema=False)
    async def ordersync_callback(request: Request):
        # Bound bytes while streaming, independent of user-supplied Content-Length.
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > 65536:
                raise HTTPException(413, 'Callback payload too large')
        raw = bytes(body)
        try:
            event = verify_callback(raw, webhook_secret,
                request.headers.get('X-OrderSync-Timestamp', ''),
                request.headers.get('X-OrderSync-Signature', ''), environment=environment)
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, 'Invalid OrderSync callback') from None
        try:
            result = await db.rpc('ordersync_apply_callback', {
                'p_event': event, 'p_payload_hash': hashlib.sha256(raw).hexdigest(),
            })
        except Exception:
            # Retry a DB outage or transaction rejection; never log callback PII/secret.
            raise HTTPException(503, 'Callback could not be applied') from None
        return {'received': True, 'result': result}
    return ordersync_callback
