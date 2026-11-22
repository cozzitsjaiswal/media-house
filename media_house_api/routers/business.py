"""Service packages, orders, and payments endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_current_user,
    get_store,
    operator_only,
    prospect_or_404,
    scoped_get_or_404,
    viewer_or_above,
)
from ..models.schemas import OrderCreate, OrderOut, PackageCreate, PackageOut, PaymentCreate, PaymentOut

router = APIRouter()


def _package(payload: dict) -> dict:
    return {
        "id": payload["id"],
        "name": payload["name"],
        "description": payload["description"],
        "price_amount": payload["price_amount"],
        "currency": payload["currency"],
        "active": bool(payload["active"]),
        "delivery_notes": payload["delivery_notes"],
        "created_at": payload["created_at"],
        "updated_at": payload["updated_at"],
    }


def _order_or_404(order_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the order only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(store.get_order_request, order_id, current, code="order_not_found", message="order request not found")


@router.get("/service-packages", response_model=list[PackageOut])
def list_packages(
    include_inactive: bool = False,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    packages = store.list_service_packages(include_inactive=include_inactive)
    return [_package(p) for p in packages]


@router.get("/service-packages/{package_id}", response_model=PackageOut)
def get_package(
    package_id: int,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _package(store.get_service_package(package_id))


@router.post("/service-packages", status_code=201)
def create_package(
    payload: PackageCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    package = store.create_service_package(
        name=payload.name,
        description=payload.description,
        price_amount=payload.price_amount,
        currency=payload.currency,
        active=payload.active,
        delivery_notes=payload.delivery_notes,
        actor=current["name"],
    )
    return _package(package)


@router.put("/service-packages/{package_id}", status_code=200)
def update_package(
    package_id: int,
    payload: PackageCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _package(store.update_service_package(package_id, actor=current["name"], **payload.model_dump()))


@router.get("/prospects/{prospect_id}/orders", response_model=list[OrderOut])
def list_orders(
    prospect_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[OrderOut]:
    prospect_or_404(prospect_id, current, store)
    orders = store.list_order_requests(
        prospect_id=prospect_id, company_id=company_scope(current)
    )
    return [
        OrderOut(
            id=o["id"],
            prospect_id=o["prospect_id"],
            company_name=o["company_name"],
            package_id=o["package_id"],
            package_name=o["package_name"],
            amount=o["amount"],
            currency=o["currency"],
            status=o["status"],
            requested_by=o["requested_by"],
            notes=o["notes"],
            created_at=o["created_at"],
            updated_at=o["updated_at"],
        )
        for o in orders
    ]


@router.post("/prospects/{prospect_id}/orders", status_code=201)
def create_order(
    prospect_id: int,
    payload: OrderCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    prospect_or_404(prospect_id, current, store)
    order = store.create_order_request(
        prospect_id=prospect_id,
        package_id=payload.package_id,
        requested_by=current["name"],
        notes=payload.notes,
    )
    return {
        "id": order["id"],
        "prospect_id": order["prospect_id"],
        "company_name": order["company_name"],
        "package_id": order["package_id"],
        "package_name": order["package_name"],
        "amount": order["amount"],
        "currency": order["currency"],
        "status": order["status"],
        "requested_by": order["requested_by"],
        "notes": order["notes"],
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


@router.get("/orders/{order_id}/payments", response_model=list[PaymentOut])
def list_payments(
    order_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[PaymentOut]:
    _order_or_404(order_id, current, store)
    payments = store.list_payment_requests(
        order_id=order_id, company_id=company_scope(current)
    )
    return [
        PaymentOut(
            id=p["id"],
            order_id=p["order_id"],
            amount=p["amount"],
            currency=p["currency"],
            status=p["status"],
            provider_reference=p["provider_reference"],
            payment_link=p["payment_link"],
            upi_uri=p["upi_uri"],
            provider_call_performed=bool(p["provider_call_performed"]),
            created_by=p["created_by"],
            created_at=p["created_at"],
        )
        for p in payments
    ]


@router.post("/orders/{order_id}/payments", status_code=201)
def create_payment(
    order_id: int,
    payload: PaymentCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _order_or_404(order_id, current, store)
    payment = store.create_payment_request(
        order_id=order_id,
        created_by=current["name"],
        provider_reference=payload.provider_reference,
        payment_link=payload.payment_link,
        upi_uri=payload.upi_uri,
    )
    return {
        "id": payment["id"],
        "order_id": payment["order_id"],
        "amount": payment["amount"],
        "currency": payment["currency"],
        "status": payment["status"],
        "provider_reference": payment["provider_reference"],
        "payment_link": payment["payment_link"],
        "upi_uri": payment["upi_uri"],
        "provider_call_performed": bool(payment["provider_call_performed"]),
        "created_by": payment["created_by"],
        "created_at": payment["created_at"],
    }
