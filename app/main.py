from __future__ import annotations

import io
import base64
import html
import json
import math
import unicodedata
import os
import re
import shutil
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus, urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, or_, select
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from starlette.middleware.sessions import SessionMiddleware

from .connectors import ERPFlexClient, NFStockClient
from .config import DATA_DIR
from .db import (
    AccessProfile, AppUser, AuditLog, BoxType, Branch, BreadProductionParameter, Company, CollectionAutomationConfig, CollectionCustomerRule, CollectionSendLog, CommercialPriceRule, Delivery, DeliveryAssignment, DeliveryMovement,
    DeliveryOccurrence, DeliveryOccurrencePhoto, DeliveryNotice, DeliveryRule, DriverDeliveryState, DriverDocument, DriverLocation, DriverUserLink, DreExpenseMapping, FinancialTitle, LogisticsImport, LogisticsSetting, LogisticsStartPoint, Partner, Product, ProfilePermission, PurchaseInvoice, PurchaseItem, RawRecord, RotationRule, RouteOptimization, RouteOptimizationStop, SalesCfopExclusion, SalesInvoiceItem,
    Region, Responsible, Route, RouteCost, RouteStop, SalesInvoice, SalesOrder, SessionLocal, SyncAutomationConfig, SyncAutomationModule, SyncProgress, SyncRun, SyncWorkerHeartbeat, Vehicle, VehicleMaintenance,
    UserBranchAccess, UserCompanyAccess, UserPermissionOverride, UserViewPreference, UIThemeSetting, UILabelOverride, LoginBrandingSetting, create_sqlite_backup, database_status, init_db
)
from .access import access_context, add_audit, auth_configured, can, current_user, first_allowed_path
from .fiscal_rules import active_excluded_cfops, excluded_invoice_ids, invoice_cfops, normalize_cfop
from .security import hash_password, verify_password
from .sync_service import start_sync, start_sync_batch, recover_interrupted_sync_runs, page_index_summary, _purchase_items_from_record, _purchase_item_value, _enrich_customer_master, _partner
from .integration_settings import (
    encryption_fingerprint, encryption_is_default, encryption_source, get_erpflex_settings, get_nfstock_settings, get_smtp_settings,
    integration_public_view, mark_test_result, save_erpflex, save_erpflex_v1, save_nfstock, save_smtp,
)
from .logistics import alerta_endereco, classificar_regiao, cliente_exibicao, endereco_busca, endereco_entrega_efetivo, maps_url, raw_channel, regiao_especial, waze_url
from .logistics_import import import_logistics_file
from .utils import deep_find, fnum, text, access_key_from, normalize_date, payload_hash, safe_json, VERIFIED_BANK_NAMES, financial_bank_wallet_fields, financial_settlement_info
from .bi_service import build_bi, SECTIONS, DRE_GROUPS
from .bi_fast import build_fast_bi, build_fast_detail, _financial_raw_partner_identity
from .xml_parser import parse_nfe

BASE_DIR = Path(__file__).resolve().parent
APP_NAME = os.getenv("APP_NAME") or "Plataforma Gestão Integrada"
APP_USER = os.getenv("APP_USER") or "admin"
APP_PASSWORD = os.getenv("APP_PASSWORD") or ""
SECRET_KEY = os.getenv("SECRET_KEY") or "desenvolvimento-troque-em-producao"

MOBILE_USER_AGENT_RE = re.compile(r"android|iphone|ipad|ipod|mobile|windows phone|opera mini|opera mobi", re.I)

def _is_mobile_request(request: Request) -> bool:
    # Client Hint (Chrome/Edge Android) when available, with User-Agent fallback.
    if (request.headers.get("sec-ch-ua-mobile") or "").strip() == "?1":
        return True
    return bool(MOBILE_USER_AGENT_RE.search(request.headers.get("user-agent") or ""))

app = FastAPI(title=APP_NAME, version="1.3.93")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
UPLOADS_DIR = DATA_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")

@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(
        str(BASE_DIR / "static" / "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["cliente_exibicao"] = cliente_exibicao
templates.env.globals["endereco_busca"] = endereco_busca
templates.env.globals["endereco_entrega_efetivo"] = endereco_entrega_efetivo
templates.env.globals["maps_url"] = maps_url
templates.env.globals["waze_url"] = waze_url
templates.env.globals["alerta_endereco"] = alerta_endereco


@app.on_event("startup")
def startup():
    global _collection_worker_started
    init_db()
    recover_interrupted_sync_runs()
    if not _collection_worker_started:
        threading.Thread(target=_collection_worker, name="collection-auto", daemon=True).start()
        _collection_worker_started = True


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    public = path in {"/login", "/health", "/sw.js"} or path.startswith("/static/")
    with SessionLocal() as db:
        configured = auth_configured(db)
        if not public and configured and not request.session.get("user_id"):
            if request.method == "GET" and not path.startswith("/api/"):
                return RedirectResponse("/login", status_code=303)
            return JSONResponse({"error": "não autenticado"}, status_code=401)
        if not public and configured:
            try:
                ctx = access_context(db, request)
            except Exception:
                request.session.clear()
                return RedirectResponse("/login", status_code=303)
            required = required_permission(request.method, path)
            if required and not can(ctx, required):
                try:
                    add_audit(db, ctx, "ACESSO_NEGADO", "route", path, f"{request.method.upper()} exige {required}")
                    db.commit()
                except Exception:
                    db.rollback()
                if path.startswith("/api/"):
                    return JSONResponse({"error": "sem permissão", "permission": required}, status_code=403)
                safe = first_allowed_path(ctx, mobile=_is_mobile_request(request))
                return RedirectResponse(f"/sem-acesso?permission={quote_plus(required)}&next={quote_plus(safe)}", status_code=303)
    return await call_next(request)


# SessionMiddleware precisa envolver o middleware de autenticação para request.session existir.
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, same_site="lax", https_only=False)


def required_permission(method: str, path: str) -> str | None:
    method = method.upper()
    # Regras específicas devem vir antes dos prefixos gerais.
    if path == "/":
        return "dashboard.view"
    if path == "/mobile":
        return "dashboard.view"

    exact_or_prefix = [
        ("/administracao", "admin.manage"),
        ("/aparencia", "ui.customize"),
        ("/dashboard-gerencial", "bi.view"),
        ("/bi/sincronizar", "sync.manage"),
        ("/bi/sincronizacao-status", "sync.manage"),
        ("/bi", "bi.view"),
        ("/sincronizacao", "sync.manage"),
        ("/integracoes", "sync.manage"),
        ("/sistema/backup", "admin.manage"),
        ("/financeiro/cobranca", "financeiro.manage"),
        ("/financeiro/enriquecer", "financeiro.manage"),
        ("/financeiro/lote", "financeiro.manage"),
        ("/faturamento/cfops-excluidos", "faturamento.manage"),
        ("/faturamento/regras-comerciais", "faturamento.manage"),
        ("/faturamento/atualizar-itens", "faturamento.manage"),
        ("/compras/atualizar-itens", "compras.manage"),
        ("/cadastros", "cadastros.view"),
        ("/faturamento", "faturamento.manage" if method != "GET" else "faturamento.view"),
        ("/financeiro", "financeiro.manage" if method != "GET" else "financeiro.view"),
        ("/compras", "compras.manage" if method != "GET" else "compras.view"),
        ("/importar-logistica", "importar.manage"),
        ("/producao-paes/parametros", "parametros.manage" if method != "GET" else "logistica.view"),
        ("/producao-paes", "logistica.view"),
        ("/roteirizar", "roteirizar.manage" if method != "GET" else "roteirizar.view"),
        ("/painel-entregas/aviso", "ocorrencias.manage"),
        ("/painel-entregas", "painel_entregas.view"),
        ("/painel-gerencial", "painel_gerencial.view"),
        ("/relatorios-gerenciais", "relatorios.view"),
        ("/logistica", "logistica.edit" if method != "GET" else "logistica.view"),
        ("/roteiros", "roteiros.manage" if method != "GET" else "roteiros.view"),
        ("/baixa-entregas", "baixa.manage"),
        ("/entregas/", "baixa.manage" if method != "GET" else "logistica.view"),
        ("/ocorrencias", "ocorrencias.manage" if method != "GET" else "ocorrencias.view"),
        ("/responsaveis", "responsaveis.manage" if method != "GET" else "responsaveis.view"),
        ("/regras-entrega", "regras.manage" if method != "GET" else "logistica.view"),
        ("/parametros-logistica", "parametros.manage" if method != "GET" else "logistica.view"),
        ("/custos-roteiro", "roteiros.manage" if method != "GET" else "roteiros.view"),
        ("/frota", "frota.manage" if method != "GET" else "frota.view"),
        ("/motorista", "motorista.portal"),
        ("/rodizio-logistica", "frota.manage" if method != "GET" else "frota.view"),
        ("/ponto-partida-logistica", "parametros.manage" if method != "GET" else "logistica.view"),
        ("/otimizacao-rota", "roteiros.manage" if method != "GET" else "roteiros.view"),
        ("/diagnostico", "diagnostico.view"),
        ("/api/v1/", "api.read"),
        ("/api/sync/", "sync.manage"),
        ("/docs", "diagnostico.view"),
        ("/openapi.json", "diagnostico.view"),
    ]
    for prefix, perm in exact_or_prefix:
        if path.startswith(prefix):
            return perm
    return None


UI_HIDE_PREFIX = "__UI_HIDE__:"

DEFAULT_UI_THEME = {
    "primary_color": "#2463eb", "nav_color": "#111b2b", "secondary_color": "#edf1f6", "secondary_text_color": "#142642", "success_color": "#0c9f6e",
    "warning_color": "#c77a00", "danger_color": "#d64545", "background_color": "#f4f7fb",
    "panel_color": "#ffffff", "text_color": "#10233f", "button_text_color": "#ffffff",
}

DEFAULT_LOGIN_BRANDING = {
    "title": "BI ERPFLEX",
    "subtitle": "Núcleo central · acesso por usuário e perfil",
    "button_text": "Entrar",
    "card_position": "center",
    "logo_data": None,
    "background_data": None,
    "show_brand_mark": True,
}

BI_FINE_PERMISSIONS = [
    ("bi.overview", "Visão executiva", "Cards gerais e visão inicial do BI."),
    ("bi.sales", "Faturamento", "Faturamento, NF-e e evolução de vendas."),
    ("bi.receivables", "Contas a Receber", "Carteira, vencidos, recebimentos, clientes e aging."),
    ("bi.payables", "Contas a Pagar", "Carteira, vencidos, pagamentos e fornecedores."),
    ("bi.cashflow", "Fluxo de Caixa", "Entradas, saídas, fluxo líquido e agenda financeira."),
    ("bi.dre", "DRE Gerencial", "DRE, grupos e indicadores de resultado."),
    ("bi.commercial", "Comercial", "Vendedores, clientes, categorias e subcategorias."),
    ("bi.prices", "Preços e auditoria", "Tabela de preços e auditoria de preço praticado."),
    ("bi.purchases", "Compras", "Compras e fornecedores no BI."),
    ("bi.logistics", "Estoque e Logística", "Indicadores de estoque, regiões e logística."),
    ("bi.alerts", "Alertas e oportunidades", "Alertas gerenciais e oportunidades."),
]
BI_SECTION_PERMISSIONS = {
    "visao-geral": "bi.overview", "faturamento": "bi.sales",
    "contas-receber": "bi.receivables", "contas-pagar": "bi.payables",
    "fluxo-caixa": "bi.cashflow", "dre": "bi.dre",
    "vendedores": "bi.commercial", "clientes": "bi.commercial", "produtos": "bi.commercial",
    "compras": "bi.purchases", "estoque-logistica": "bi.logistics", "alertas": "bi.alerts",
}
BI_DETAIL_PERMISSIONS = {
    "ar": "bi.receivables", "ar-open": "bi.receivables", "ar-overdue": "bi.receivables",
    "ar-due": "bi.receivables", "ar-received": "bi.receivables", "ar-contract": "bi.receivables",
    "ar-bank": "bi.receivables", "ar-aging": "bi.receivables", "top-clients": "bi.receivables",
    "ap": "bi.payables", "ap-open": "bi.payables", "ap-overdue": "bi.payables",
    "ap-due": "bi.payables", "ap-paid": "bi.payables", "ap-supplier": "bi.payables", "top-suppliers": "bi.payables",
    "sales": "bi.sales", "sales-client": "bi.sales", "sales-zone": "bi.sales", "sales-state": "bi.sales",
    "sales-payment-practiced": "bi.sales", "sales-terms": "bi.sales", "sales-value-range": "bi.sales", "sales-period": "bi.sales",
    "commercial": "bi.commercial", "commercial-seller": "bi.commercial", "commercial-category": "bi.commercial",
    "commercial-subcategory": "bi.commercial", "commercial-price-table": "bi.prices", "sales-price-audit": "bi.prices",
    "cash-period": "bi.cashflow", "agenda-7": "bi.cashflow",
}

def _bi_access_map(ac):
    return {perm.split('.', 1)[1]: can(ac, perm) for perm, _label, _desc in BI_FINE_PERMISSIONS}

def _bi_denied_response(request: Request, permission: str):
    safe = "/"
    with SessionLocal() as db:
        try:
            ac = access_context(db, request)
            safe = first_allowed_path(ac, mobile=_is_mobile_request(request))
            add_audit(db, ac, "ACESSO_NEGADO", "bi", permission, f"BI exige {permission}")
            db.commit()
        except Exception:
            db.rollback()
    if request.headers.get("x-requested-with") == "fetch":
        return HTMLResponse('<div class="alert error">Seu usuário não possui acesso a esta informação do BI.</div>', status_code=403)
    return RedirectResponse(f"/sem-acesso?permission={quote_plus(permission)}&next={quote_plus(safe)}", status_code=303)

def render(request: Request, template: str, **ctx):
    theme = dict(DEFAULT_UI_THEME)
    login_branding = dict(DEFAULT_LOGIN_BRANDING)
    label_overrides = {}
    hidden_controls = {}
    with SessionLocal() as db:
        branding_row = db.get(LoginBrandingSetting, 1)
        if branding_row:
            for key in login_branding:
                value = getattr(branding_row, key, None)
                if value is not None:
                    login_branding[key] = value
        configured = auth_configured(db)
        ac = None
        if not configured or request.session.get("user_id"):
            try:
                ac = access_context(db, request)
            except Exception:
                ac = None
        ui_company = ac.company if ac and ac.company else db.scalar(select(Company).order_by(Company.id).limit(1))
        if ui_company:
            row = db.scalar(select(UIThemeSetting).where(UIThemeSetting.company_id == ui_company.id).limit(1))
            if row:
                for key in theme:
                    value = getattr(row, key, None)
                    if value:
                        theme[key] = value
            labels = db.scalars(select(UILabelOverride).where(
                UILabelOverride.company_id == ui_company.id, UILabelOverride.active.is_(True)
            ).order_by(UILabelOverride.original_text)).all()
            label_overrides = {
                r.original_text: r.custom_text for r in labels
                if r.original_text and r.custom_text and not r.original_text.startswith(UI_HIDE_PREFIX)
            }
            hidden_controls = {
                r.original_text[len(UI_HIDE_PREFIX):]: (r.custom_text or "Botão oculto") for r in labels
                if r.original_text and r.original_text.startswith(UI_HIDE_PREFIX)
            }
    if ac:
        bi_paths = [("bi.overview", "/bi/visao-geral"), ("bi.sales", "/bi/faturamento"),
                    ("bi.receivables", "/bi/contas-receber"), ("bi.payables", "/bi/contas-pagar"),
                    ("bi.cashflow", "/bi/fluxo-caixa"), ("bi.dre", "/bi/dre"),
                    ("bi.commercial", "/bi/vendedores"), ("bi.purchases", "/bi/compras"),
                    ("bi.logistics", "/bi/estoque-logistica"), ("bi.alerts", "/bi/alertas")]
        bi_home_url = next((path for perm, path in bi_paths if can(ac, perm)), "/bi/visao-geral")
        bi_available = can(ac, "bi.view") and any(can(ac, perm) for perm, _path in bi_paths)
        ctx.update({
            "company": ctx.get("company") or ac.company, "branch": ac.branch, "current_user": ac.user,
            "current_profile": ac.profile, "permissions": ac.permissions, "available_companies": ac.companies,
            "available_branches": ac.branches, "can_perm": lambda p: can(ac, p),
            "home_url": first_allowed_path(ac, mobile=_is_mobile_request(request)),
            "bi_home_url": bi_home_url, "bi_available": bi_available,
        })
    else:
        ctx.update({"branch": None, "current_user": None, "current_profile": None, "permissions": set(),
                    "available_companies": [], "available_branches": [], "can_perm": lambda p: False, "home_url": "/",
                    "bi_home_url": "/bi/visao-geral", "bi_available": False})
    ua = request.headers.get("user-agent") or ""
    native_app = "BI-ERPFLEX-App" in ua
    ctx.update({"request": request, "app_name": APP_NAME, "auth_enabled": configured,
                "ui_theme": theme, "ui_label_overrides": label_overrides, "ui_hidden_controls": hidden_controls,
                "login_branding": login_branding, "native_app": native_app})
    return templates.TemplateResponse(template, ctx)


def company_context(db, request: Request):
    ac = access_context(db, request)
    return ac.company.id, ac.company


@app.get("/health")
def health():
    return {"ok": True, "version": "1.3.93", "schema": database_status().get("schema_version"), "erpflex_engine": (os.getenv("ERPFLEX_ENGINE") or "go_v78")}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html", error=None)


@app.post("/login")
def login(request: Request, user: str = Form(""), password: str = Form(""), mobile_hint: str = Form("")):
    with SessionLocal() as db:
        row = db.scalar(select(AppUser).where(func.lower(AppUser.username) == user.strip().lower(), AppUser.active.is_(True)).limit(1))
        if row and verify_password(password, row.password_hash):
            request.session.clear()
            request.session["user_id"] = row.id
            row.last_login_at = datetime.utcnow()
            db.commit()
            ac = access_context(db, request)
            request.session["company_id"] = ac.company.id
            if ac.branch:
                request.session["branch_id"] = ac.branch.id
            landing = first_allowed_path(ac, mobile=(mobile_hint == "1" or _is_mobile_request(request)))
            return RedirectResponse(landing, status_code=303)
    return render(request, "login.html", error="Usuário ou senha inválidos.")


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/sem-acesso", response_class=HTMLResponse)
def sem_acesso(request: Request, permission: str = "", next: str = "/"):
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    return render(request, "sem_acesso.html", required_permission_name=permission, safe_next=safe_next)


def _dashboard_counts(db, cid: int) -> dict:
    return {
        "orders": db.scalar(select(func.count(SalesOrder.id)).where(SalesOrder.company_id == cid)) or 0,
        "sales_invoices": db.scalar(select(func.count(SalesInvoice.id)).where(SalesInvoice.company_id == cid)) or 0,
        "purchase_invoices": db.scalar(select(func.count(PurchaseInvoice.id)).where(PurchaseInvoice.company_id == cid)) or 0,
        "products": db.scalar(select(func.count(Product.id)).where(Product.company_id == cid)) or 0,
        "partners": db.scalar(select(func.count(Partner.id)).where(Partner.company_id == cid)) or 0,
        "deliveries": db.scalar(select(func.count(Delivery.id)).where(Delivery.company_id == cid)) or 0,
        "receivable": db.scalar(select(func.count(FinancialTitle.id)).where(FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER")) or 0,
        "payable": db.scalar(select(func.count(FinancialTitle.id)).where(FinancialTitle.company_id == cid, FinancialTitle.kind.in_(["PAGAR", "DESPESA"]))) or 0,
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    if _is_mobile_request(request) and request.query_params.get("desktop") != "1":
        return RedirectResponse("/mobile", status_code=302)
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        counts = _dashboard_counts(db, cid)
        recon = dict(db.execute(
            select(PurchaseInvoice.reconciliation_status, func.count(PurchaseInvoice.id))
            .where(PurchaseInvoice.company_id == cid)
            .group_by(PurchaseInvoice.reconciliation_status)
        ).all())
        last_runs = db.scalars(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(8)).all()
        latest = db.scalar(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(1))
    return render(request, "dashboard.html", company=company, counts=counts, recon=recon, runs=last_runs, latest=latest)


@app.get("/mobile", response_class=HTMLResponse)
def mobile_home(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        counts = _dashboard_counts(db, cid)
        latest = db.scalar(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(1))
    return render(request, "mobile_home.html", company=company, counts=counts, latest=latest)


def _date_value(value: str | None):
    if not value:
        return None
    raw = str(value).strip()[:10]
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        try:
            return datetime.strptime(raw, "%d/%m/%Y").date()
        except Exception:
            return None


def _mgmt_period_bounds(date_from: str = "", date_to: str = "", period: str = "month"):
    today = date.today()
    if period == "custom" and date_from and date_to:
        try:
            return datetime.strptime(date_from[:10], "%Y-%m-%d").date(), datetime.strptime(date_to[:10], "%Y-%m-%d").date()
        except Exception:
            pass
    if period == "today":
        return today, today
    if period == "7":
        return today - timedelta(days=6), today
    if period == "30":
        return today - timedelta(days=29), today
    if period == "90":
        return today - timedelta(days=89), today
    if period == "year":
        return date(today.year, 1, 1), today
    return date(today.year, today.month, 1), today


def _in_period(value: str | None, start: date, end: date) -> bool:
    d = _date_value(value)
    return bool(d and start <= d <= end)


def _month_key(value: str | None) -> str | None:
    d = _date_value(value)
    return f"{d.year:04d}-{d.month:02d}" if d else None


def _series(rows, date_attr: str, value_attr: str, start: date, end: date):
    span = (end - start).days
    mode_month = span > 62
    buckets = {}
    for row in rows:
        d = _date_value(getattr(row, date_attr, None))
        if not d or d < start or d > end:
            continue
        key = f"{d.year:04d}-{d.month:02d}" if mode_month else d.isoformat()
        buckets[key] = buckets.get(key, 0.0) + float(getattr(row, value_attr, 0) or 0)
    if mode_month:
        cur = date(start.year, start.month, 1)
        stop = date(end.year, end.month, 1)
        keys = []
        while cur <= stop:
            keys.append(f"{cur.year:04d}-{cur.month:02d}")
            cur = date(cur.year + (cur.month == 12), 1 if cur.month == 12 else cur.month + 1, 1)
        labels = [datetime.strptime(k, "%Y-%m").strftime("%m/%Y") for k in keys]
    else:
        keys = [(start + timedelta(days=i)).isoformat() for i in range(span + 1)]
        labels = [datetime.strptime(k, "%Y-%m-%d").strftime("%d/%m") for k in keys]
    return {"labels": labels, "values": [round(buckets.get(k, 0.0), 2) for k in keys]}


def _top_partner(db, rows, partner_attr: str, value_attr: str, limit: int = 8):
    sums = {}
    for row in rows:
        pid = getattr(row, partner_attr, None)
        if pid:
            sums[pid] = sums.get(pid, 0.0) + float(getattr(row, value_attr, 0) or 0)
    if not sums:
        return []
    partners = {p.id: p for p in db.scalars(select(Partner).where(Partner.id.in_(list(sums.keys())))).all()}
    out = []
    for pid, val in sorted(sums.items(), key=lambda x: x[1], reverse=True)[:limit]:
        p = partners.get(pid)
        out.append({"name": (p.trade_name or p.name) if p else f"ID {pid}", "value": round(val, 2)})
    return out


def _financial_status_rows(rows, today: date):
    status = {"Pago": 0.0, "Em aberto": 0.0, "Parcial": 0.0, "Vencido": 0.0}
    for r in rows:
        value = float(r.value or 0)
        paid = float(r.paid_value or 0)
        saldo = max(value - paid, 0.0)
        if saldo <= 0.005:
            status["Pago"] += value
            continue
        due = _date_value(r.due_date)
        if paid > 0:
            status["Parcial"] += saldo
        elif due and due < today:
            status["Vencido"] += saldo
        else:
            status["Em aberto"] += saldo
    return [{"name": k, "value": round(v, 2)} for k, v in status.items() if v > 0]


def _aging_receivables(rows, today: date):
    buckets = {"A vencer": 0.0, "1–30 dias": 0.0, "31–60 dias": 0.0, "61–90 dias": 0.0, "> 90 dias": 0.0}
    for r in rows:
        saldo = max(float(r.value or 0) - float(r.paid_value or 0), 0.0)
        if saldo <= 0.005:
            continue
        due = _date_value(r.due_date)
        if not due or due >= today:
            buckets["A vencer"] += saldo
            continue
        days = (today - due).days
        if days <= 30:
            buckets["1–30 dias"] += saldo
        elif days <= 60:
            buckets["31–60 dias"] += saldo
        elif days <= 90:
            buckets["61–90 dias"] += saldo
        else:
            buckets["> 90 dias"] += saldo
    return [{"name": k, "value": round(v, 2)} for k, v in buckets.items()]


@app.get("/dashboard-gerencial", response_class=HTMLResponse)
def dashboard_gerencial_legacy(request: Request):
    query = request.url.query
    with SessionLocal() as db:
        ac = access_context(db, request)
        target = first_allowed_path(ac, mobile=False)
        if not target.startswith("/bi/"):
            return RedirectResponse(target, status_code=302)
    return RedirectResponse(target + (f"?{query}" if query else ""), status_code=302)


def _bi_filters_from_request(request: Request) -> dict[str, str]:
    keys = ("customer_id", "supplier_id", "state", "city", "bank", "wallet", "situation", "product", "seller", "compare_mode", "compare_from", "compare_to")
    return {k: (request.query_params.get(k) or "").strip() for k in keys}


@app.get("/bi", response_class=HTMLResponse)
def bi_home(request: Request):
    with SessionLocal() as db:
        ac = access_context(db, request)
        return RedirectResponse(first_allowed_path(ac, mobile=False), status_code=302)


@app.get("/bi/export.xlsx")
def bi_export_excel(request: Request, period: str = "month", date_from: str = "", date_to: str = ""):
    filters = _bi_filters_from_request(request)
    with SessionLocal() as db:
        ac = access_context(db, request)
        allowed = _bi_access_map(ac)
        if not any(allowed.values()):
            return _bi_denied_response(request, "bi.view")
        cid, company = ac.company.id, ac.company
        data = build_bi(db, cid, period, date_from, date_to, filters)

    wb = Workbook()
    ws = wb.active
    ws.title = "Resumo permitido"
    ws.append(["BI Gerencial", company.trade_name or company.name])
    ws.append(["Período", f"{data['meta']['start'].strftime('%d/%m/%Y')} a {data['meta']['end'].strftime('%d/%m/%Y')}"])
    ws.append([])
    ws.append(["Indicador", "Valor"])
    permitted_metrics = []
    if allowed.get("sales"):
        permitted_metrics += [("Faturamento", data['overview']['sales']), ("NF-e emitidas", data['overview']['sales_docs'])]
    if allowed.get("receivables"):
        permitted_metrics += [("Contas a receber em aberto", data['overview']['ar_open']), ("Inadimplência", data['overview']['overdue'])]
    if allowed.get("payables"):
        permitted_metrics += [("Contas a pagar em aberto", data['overview']['ap_open'])]
    if allowed.get("cashflow"):
        permitted_metrics += [("Recebido no período", data['overview']['received']), ("Pago no período", data['overview']['paid'])]
    if allowed.get("commercial"):
        permitted_metrics += [("Clientes que compraram", data['overview']['customers_bought'])]
    for label, value in permitted_metrics:
        ws.append([label, value])
    for cell in ws[4]: cell.font = Font(bold=True)
    ws.column_dimensions['A'].width = 34; ws.column_dimensions['B'].width = 24

    def add_table(title, rows, cols):
        sh = wb.create_sheet(title)
        sh.append(cols)
        for row in rows:
            sh.append([row.get(c) for c in cols])
        for cell in sh[1]: cell.font = Font(bold=True)
        for col in range(1, len(cols)+1): sh.column_dimensions[get_column_letter(col)].width = 22

    if allowed.get("sales"):
        add_table("Faturamento", data['sales']['documents'], ["number","date","partner","value"])
    if allowed.get("receivables"):
        add_table("Receber", data['receivables']['titles'], ["document","partner","due","value","paid","balance","bank","wallet"])
    if allowed.get("payables"):
        add_table("Pagar", data['payables']['titles'], ["document","partner","due","status","days_overdue","value","paid","balance"])
        pagar = wb.create_sheet("Pagar Resumo")
        pagar.append(["Contas a Pagar", company.trade_name or company.name])
        pagar.append(["Período", f"{data['meta']['start'].strftime('%d/%m/%Y')} a {data['meta']['end'].strftime('%d/%m/%Y')}"])
        pagar.append([]); pagar.append(["Indicador", "Valor"])
        for label, value in [("Previsto no período", data['payables']['planned']), ("Realizado no período", data['payables']['realized']),
                             ("Desvio realizado x previsto", data['payables']['variance']), ("Execução do previsto (%)", data['payables']['execution_pct']),
                             ("Vencido em aberto", data['payables']['overdue']), ("Títulos vencidos", data['payables']['overdue_count']),
                             ("Pago em atraso no período", data['payables']['paid_late']), ("Total em aberto", data['payables']['open']),
                             ("Total a vencer", data['payables']['due'])]:
            pagar.append([label, value])
        if allowed.get("cashflow"):
            pagar.append([]); pagar.append(["Fluxo de caixa de curto prazo", "Pagamentos previstos", "Recebimentos conhecidos", "Saldo líquido", "Cobertura %"])
            for row in data['payables']['short_cashflow']:
                pagar.append([f"Próximos {row['days']} dias", row['payables'], row['receivables'], row['net'], row['coverage_pct']])
        for col in range(1,6): pagar.column_dimensions[get_column_letter(col)].width = 28
    if allowed.get("purchases"):
        add_table("Compras", data['purchases']['documents'], ["number","date","partner","value","reconciliation"])
    if allowed.get("dre"):
        dre = wb.create_sheet("DRE Gerencial")
        dre.append(["DRE Gerencial", company.trade_name or company.name])
        dre.append(["Período", f"{data['meta']['start'].strftime('%d/%m/%Y')} a {data['meta']['end'].strftime('%d/%m/%Y')}"])
        dre.append(["Observação", "Demonstrativo gerencial. Linhas sem base confiável permanecem como Dados indisponíveis."])
        dre.append([]); dre.append(["Linha", "Período atual", "Período anterior", "Variação %", "Disponível", "Critério"])
        for row in data["dre"]["rows"]:
            dre.append([row["label"], row["value"], row["previous"], row["variation"], "Sim" if row["available"] else "Não", row["note"]])
        dre.column_dimensions['A'].width=42; dre.column_dimensions['B'].width=22; dre.column_dimensions['C'].width=22; dre.column_dimensions['D'].width=16; dre.column_dimensions['E'].width=14; dre.column_dimensions['F'].width=70

    out = io.BytesIO(); wb.save(out); out.seek(0)
    filename = f"BI_Gerencial_{data['meta']['start'].isoformat()}_{data['meta']['end'].isoformat()}.xlsx"
    return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.post("/bi/dre/classificacao")
async def bi_dre_classificacao(request: Request):
    form = await request.form()
    categories = [str(x or "").strip() for x in form.getlist("source_category")]
    groups = [str(x or "NAO_CLASSIFICADO").strip() for x in form.getlist("dre_group")]
    with SessionLocal() as db:
        ac = access_context(db, request)
        if not can(ac, "bi.dre"):
            return _bi_denied_response(request, "bi.dre")
        cid, company = ac.company.id, ac.company
        for category, group in zip(categories, groups):
            if not category:
                continue
            if group not in DRE_GROUPS:
                group = "NAO_CLASSIFICADO"
            row = db.scalar(select(DreExpenseMapping).where(
                DreExpenseMapping.company_id == cid, DreExpenseMapping.source_category == category
            ).limit(1))
            if not row:
                row = DreExpenseMapping(company_id=cid, source_category=category, dre_group=group)
                db.add(row)
            else:
                row.dre_group = group
        db.commit()
    query = {
        "period": str(form.get("period") or "month"),
        "date_from": str(form.get("date_from") or ""),
        "date_to": str(form.get("date_to") or ""),
    }
    for key in ("customer_id","supplier_id","state","city","bank","wallet","situation","product","seller"):
        value = str(form.get(key) or "").strip()
        if value:
            query[key] = value
    return RedirectResponse("/bi/dre?" + urlencode(query), status_code=303)


@app.get("/bi/analise/{section}", response_class=HTMLResponse)
def bi_advanced_analysis(request: Request, section: str, period: str = "month", date_from: str = "", date_to: str = ""):
    if section not in SECTIONS:
        return RedirectResponse("/bi/visao-geral", status_code=302)
    permission = BI_SECTION_PERMISSIONS.get(section, "bi.overview")
    filters = _bi_filters_from_request(request)
    with SessionLocal() as db:
        ac = access_context(db, request)
        if not can(ac, permission):
            return _bi_denied_response(request, permission)
        cid, company = ac.company.id, ac.company
        data = build_bi(db, cid, period, date_from, date_to, filters)
    return render(request, "bi_legacy.html", company=company, data=data, sections=SECTIONS, section=section, section_title=SECTIONS[section], period=period, filters=filters, bi_access=_bi_access_map(ac))


@app.get("/bi/detalhe/{detail_key}", response_class=HTMLResponse)
def bi_fast_detail(request: Request, detail_key: str, period: str = "month", date_from: str = "", date_to: str = "", q: str = ""):
    permission = BI_DETAIL_PERMISSIONS.get(detail_key, "bi.overview")
    with SessionLocal() as db:
        ac = access_context(db, request)
        if not can(ac, permission):
            return _bi_denied_response(request, permission)
        cid, company = ac.company.id, ac.company
        detail = build_fast_detail(db, cid, detail_key, period, date_from, date_to, q)
    return render(request, "bi_fast_detail.html", company=company, detail=detail)


@app.get("/bi/{section}", response_class=HTMLResponse)
def bi_section(request: Request, section: str, period: str = "month", date_from: str = "", date_to: str = ""):
    if section not in SECTIONS:
        return RedirectResponse("/bi/visao-geral", status_code=302)
    permission = BI_SECTION_PERMISSIONS.get(section, "bi.overview")
    with SessionLocal() as db:
        ac = access_context(db, request)
        if not can(ac, permission):
            return _bi_denied_response(request, permission)
        cid, company = ac.company.id, ac.company
        data = build_fast_bi(db, cid, period, date_from, date_to)
        bi_access = _bi_access_map(ac)
    return render(request, "bi_fast.html", company=company, data=data, sections=SECTIONS, section=section, section_title="BI Gerencial", period=period, bi_access=bi_access)


@app.post("/bi/sincronizar")
def bi_sync_now(request: Request):
    now = datetime.utcnow()
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        cfg = db.scalar(select(SyncAutomationConfig).where(SyncAutomationConfig.company_id == cid).limit(1))
        if not cfg or not cfg.active:
            return JSONResponse({
                "ok": False,
                "error": "A sincronização automática está pausada. Ative-a em Sistema → Sincronização antes de usar este botão.",
            }, status_code=409)
        rows = db.scalars(select(SyncAutomationModule).where(
            SyncAutomationModule.company_id == cid,
            SyncAutomationModule.enabled.is_(True),
        ).order_by(SyncAutomationModule.id.asc())).all()
        if not rows:
            return JSONResponse({
                "ok": False,
                "error": "Nenhum módulo está habilitado para sincronização. Configure os módulos em Sistema → Sincronização.",
            }, status_code=409)
        modules = [str(row.module) for row in rows]
        for row in rows:
            row.next_run_at = now
        add_audit(db, ac, "SYNC_DASHBOARD_SOLICITADO", "sync", None, "Módulos: " + ", ".join(modules))
        db.commit()
    return JSONResponse({
        "ok": True,
        "queued": modules,
        "queued_at": now.isoformat(),
        "message": f"Sincronização solicitada para {len(modules)} módulo(s).",
    }, status_code=202)


@app.get("/bi/sincronizacao-status")
def bi_sync_status(request: Request):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        cfg = db.scalar(select(SyncAutomationConfig).where(SyncAutomationConfig.company_id == cid).limit(1))
        heartbeat = db.scalar(select(SyncWorkerHeartbeat).where(
            SyncWorkerHeartbeat.company_id == cid
        ).order_by(SyncWorkerHeartbeat.heartbeat_at.desc()).limit(1))
        active_runs = db.scalars(select(SyncRun).where(
            SyncRun.company_id == cid, SyncRun.status.in_(["PENDENTE", "EM_EXECUCAO"])
        ).order_by(SyncRun.id.desc()).limit(20)).all()
        latest = db.scalar(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(1))
        enabled_count = db.scalar(select(func.count(SyncAutomationModule.id)).where(
            SyncAutomationModule.company_id == cid, SyncAutomationModule.enabled.is_(True)
        )) or 0
        return JSONResponse({
            "ok": True,
            "automation_active": bool(cfg.active) if cfg else False,
            "enabled_modules": int(enabled_count),
            "worker": {
                "status": heartbeat.status if heartbeat else "SEM SINAL",
                "module": heartbeat.current_module if heartbeat else None,
                "heartbeat_at": heartbeat.heartbeat_at.isoformat() if heartbeat and heartbeat.heartbeat_at else None,
                "message": heartbeat.message if heartbeat else None,
            },
            "active_runs": len(active_runs),
            "latest_run": {
                "id": latest.id, "module": latest.module, "status": latest.status,
                "started_at": latest.started_at.isoformat() if latest and latest.started_at else None,
                "finished_at": latest.finished_at.isoformat() if latest and latest.finished_at else None,
            } if latest else None,
        })


@app.get("/sincronizacao", response_class=HTMLResponse)
def sync_page(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        runs = db.scalars(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(30)).all()
        integrations = integration_public_view(db, cid)
        page_index = page_index_summary(cid)
        worker_cfg = db.scalar(select(SyncAutomationConfig).where(SyncAutomationConfig.company_id == cid).limit(1))
        worker_modules = db.scalars(select(SyncAutomationModule).where(
            SyncAutomationModule.company_id == cid
        ).order_by(SyncAutomationModule.id.asc())).all()
        worker_hb = db.scalar(select(SyncWorkerHeartbeat).where(
            SyncWorkerHeartbeat.company_id == cid
        ).order_by(SyncWorkerHeartbeat.heartbeat_at.desc()).limit(1))
        worker_view = {"online": False, "age_seconds": None, "status": "SEM WORKER", "message": "Worker ainda não iniciou."}
        if worker_hb:
            age = max(0, int((datetime.utcnow() - worker_hb.heartbeat_at).total_seconds()))
            worker_view = {
                "online": age <= 90, "age_seconds": age, "status": worker_hb.status,
                "message": worker_hb.message, "current_module": worker_hb.current_module,
                "current_run_id": worker_hb.current_run_id, "instance_id": worker_hb.instance_id,
                "heartbeat_at": worker_hb.heartbeat_at,
            }
    today = date.today()
    return render(
        request, "sync.html", company=company, runs=runs,
        erp_configured=integrations["erpflex"]["configured"],
        nf_configured=integrations["nfstock"]["configured"],
        integrations=integrations, page_index=page_index, worker_cfg=worker_cfg,
        worker_modules=worker_modules, worker_view=worker_view,
        default_start=(today - timedelta(days=7)).isoformat(), default_end=today.isoformat(),
    )


@app.post("/sincronizacao/worker-config")
async def save_sync_worker_config(request: Request):
    form = await request.form()
    allowed = ["products", "banks", "clientes", "fornecedores", "orders", "faturamento", "receber", "pagar", "compras", "despesas"]
    enabled = set(form.getlist("modules"))
    now = datetime.utcnow()
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        cfg = db.scalar(select(SyncAutomationConfig).where(SyncAutomationConfig.company_id == cid).limit(1))
        if not cfg:
            cfg = SyncAutomationConfig(company_id=cid)
            db.add(cfg)
            db.flush()
        cfg.active = bool(form.get("active"))
        def iv(name, default, lo, hi):
            try: return max(lo, min(hi, int(form.get(name) or default)))
            except Exception: return default
        cfg.poll_seconds = iv("poll_seconds", 30, 5, 300)
        cfg.allowed_start_hour = iv("allowed_start_hour", 0, 0, 23)
        cfg.allowed_end_hour = iv("allowed_end_hour", 23, 0, 23)
        cfg.max_blocks = iv("max_blocks", 100, 1, 1000)
        cfg.master_max_pages = iv("master_max_pages", 500, 1, 2000)
        cfg.max_clients = iv("max_clients", 1000, 1, 5000)
        cfg.sales_details = bool(form.get("sales_details"))
        cfg.purchase_details = bool(form.get("purchase_details"))
        for module in allowed:
            row = db.scalar(select(SyncAutomationModule).where(
                SyncAutomationModule.company_id == cid, SyncAutomationModule.module == module
            ).limit(1))
            if not row:
                row = SyncAutomationModule(company_id=cid, module=module)
                db.add(row)
                db.flush()
            was_enabled = bool(row.enabled)
            row.enabled = module in enabled
            row.interval_minutes = iv(f"interval_{module}", row.interval_minutes or 30, 1, 10080)
            if row.enabled and (not was_enabled or row.next_run_at is None):
                row.next_run_at = now
        db.commit()
    return RedirectResponse("/sincronizacao?worker=saved", status_code=303)


@app.post("/sincronizacao/worker-executar")
async def queue_sync_worker_now(request: Request):
    form = await request.form()
    requested = set(form.getlist("modules"))
    now = datetime.utcnow()
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        rows = db.scalars(select(SyncAutomationModule).where(
            SyncAutomationModule.company_id == cid, SyncAutomationModule.enabled.is_(True)
        )).all()
        for row in rows:
            if not requested or row.module in requested:
                row.next_run_at = now
        db.commit()
    return RedirectResponse("/sincronizacao?worker=queued", status_code=303)


@app.get("/integracoes", response_class=HTMLResponse)
def integracoes(request: Request, saved: str = "", tested: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        integrations = integration_public_view(db, cid)
    return render(
        request, "integracoes.html", company=company, integrations=integrations, db_status=database_status(),
        encryption_fingerprint=encryption_fingerprint(), encryption_default=encryption_is_default(), encryption_source=encryption_source(),
        saved=saved, tested=tested,
    )


@app.post("/integracoes/erpflex")
def integracoes_erpflex(
    request: Request, base_url: str = Form("https://api.erpflex.com.br"), username: str = Form(""),
    password: str = Form(""), active: str | None = Form(None),
):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = save_erpflex(db, cid, base_url=base_url, username=username, password=password, active=bool(active))
        ac = access_context(db, request)
        add_audit(db, ac, "INTEGRACAO_SALVA", "integration", row.id, "ERPFlex atualizado; segredo não registrado no log")
        db.commit()
    return RedirectResponse("/integracoes?saved=erpflex", status_code=303)


@app.post("/integracoes/erpflex-v1")
def integracoes_erpflex_v1_legacy(request: Request):
    """Endpoint legado desativado; não salvar host/credenciais de RPService."""
    return JSONResponse(
        {"error": "A API independente de fornecedores foi desativada. Use a configuração oficial ERPFlex."},
        status_code=410,
    )


@app.post("/integracoes/nfstock")
def integracoes_nfstock(
    request: Request, base_url: str = Form("https://ms-exportacao-nfstock.pack.alterdata.com.br"),
    token: str = Form(""), crm: str = Form(""), cnpj: str = Form(""), page_size: int = Form(25),
    active: str | None = Form(None),
):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = save_nfstock(db, cid, base_url=base_url, token=token, crm=crm, cnpj=cnpj, page_size=page_size, active=bool(active))
        ac = access_context(db, request)
        add_audit(db, ac, "INTEGRACAO_SALVA", "integration", row.id, "NF Stock atualizado; token não registrado no log")
        db.commit()
    return RedirectResponse("/integracoes?saved=nfstock", status_code=303)


@app.post("/integracoes/smtp")
def integracoes_smtp(
    request: Request, host: str = Form(""), port: int = Form(587), username: str = Form(""),
    password: str = Form(""), from_email: str = Form(""), from_name: str = Form(""),
    security: str = Form("starttls"), active: str | None = Form(None),
):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = save_smtp(db, cid, host=host, port=port, username=username, password=password,
                        from_email=from_email, from_name=from_name, security=security, active=bool(active))
        ac = access_context(db, request)
        add_audit(db, ac, "INTEGRACAO_SALVA", "email_config", row.id, "SMTP atualizado; senha não registrada no log")
        db.commit()
    return RedirectResponse("/integracoes?saved=smtp", status_code=303)


def _smtp_connect(settings: dict):
    if not settings.get("active") or not settings.get("host"):
        raise RuntimeError("SMTP não configurado/ativo.")
    host = settings["host"]; port = int(settings.get("port") or 587)
    security = (settings.get("security") or "starttls").lower()
    if security == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=25, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=25)
        server.ehlo()
        if security == "starttls":
            server.starttls(context=ssl.create_default_context()); server.ehlo()
    if settings.get("username"):
        server.login(settings.get("username"), settings.get("password") or "")
    return server


def _smtp_send_boleto(settings: dict, recipient: str, subject: str, body: str, boleto_html: str, filename: str, xml_text: str = "", xml_filename: str = "") -> None:
    msg = EmailMessage()
    from_email = settings.get("from_email") or settings.get("username") or ""
    from_name = settings.get("from_name") or ""
    msg["From"] = formataddr((from_name, from_email)) if from_name else from_email
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    msg.add_attachment(boleto_html.encode("utf-8"), maintype="text", subtype="html", filename=filename)
    if xml_text:
        msg.add_attachment(xml_text.encode("utf-8"), maintype="application", subtype="xml", filename=(xml_filename or "nfe.xml"))
    server = _smtp_connect(settings)
    try:
        server.send_message(msg)
    finally:
        try: server.quit()
        except Exception: server.close()


def _smtp_send_notice(settings: dict, recipient: str, subject: str, body: str, html_body: str = "") -> None:
    """Envia aviso/cobrança sem exigir boleto bancário.

    A cobrança manual precisa funcionar também para clientes por carteira, contrato ou
    títulos sem banco. Boleto e XML continuam sendo ações independentes no Financeiro.
    """
    msg = EmailMessage()
    from_email = settings.get("from_email") or settings.get("username") or ""
    from_name = settings.get("from_name") or ""
    msg["From"] = formataddr((from_name, from_email)) if from_name else from_email
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    server = _smtp_connect(settings)
    try:
        server.send_message(msg)
    finally:
        try: server.quit()
        except Exception: server.close()


@app.post("/sistema/backup")
def sistema_backup(request: Request):
    with SessionLocal() as db:
        _cid, _company = company_context(db, request)
        ac = access_context(db, request)
        path = create_sqlite_backup("manual")
        add_audit(db, ac, "BACKUP_MANUAL", "database", None, str(path) if path else "Banco não é SQLite ou arquivo inexistente")
        db.commit()
    return RedirectResponse("/integracoes?tested=backup-ok" if path else "/integracoes?tested=backup-nao-aplicavel", status_code=303)


@app.post("/sincronizacao/erpflex")
def start_erpflex_sync(
    request: Request,
    module: str = Form(...),
    max_blocks: int = Form(20),
    start_offset: int = Form(0),
    start_page: int = Form(1),
    start_pos: int = Form(1),
    mode: str = Form("recent"),
    purchase_details: str | None = Form(None),
    sales_details: str | None = Form(None),
):
    allowed = {"products", "fornecedores", "orders", "faturamento", "receber", "pagar", "compras", "despesas"}
    if module not in allowed:
        return JSONResponse({"error": "módulo inválido"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
    run_id = start_sync(cid, "ERPFLEX", module, {
        "max_blocks": max_blocks, "start_offset": start_offset, "start_page": start_page, "start_pos": start_pos,
        "mode": mode, "purchase_details": purchase_details, "sales_details": sales_details
    })
    return RedirectResponse(f"/sincronizacao?run={run_id}", status_code=303)


@app.post("/sincronizacao/erpflex-lote")
def start_erpflex_batch_route(
    request: Request,
    modules: list[str] = Form([]),
    action: str = Form("selected"),
    start_date: str = Form(""),
    end_date: str = Form(""),
    max_blocks: int = Form(100),
    master_max_pages: int = Form(500),
    max_clients: int = Form(1000),
    purchase_details: str | None = Form(None),
    sales_details: str | None = Form(None),
):
    ordered_allowed = ["products", "banks", "fornecedores", "orders", "faturamento", "receber", "pagar", "compras", "despesas", "clientes"]
    if action == "all":
        selected = list(ordered_allowed)
    else:
        wanted = set(modules or [])
        selected = [m for m in ordered_allowed if m in wanted]
    if not selected:
        return RedirectResponse("/sincronizacao?error=selecione-modulos", status_code=303)
    try:
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        if d2 < d1:
            start_date, end_date = end_date, start_date
    except Exception:
        return RedirectResponse("/sincronizacao?error=periodo-invalido", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
    run_ids = start_sync_batch(cid, selected, {
        "mode": "period",
        "start_date": start_date,
        "end_date": end_date,
        "max_blocks": max(1, min(1000, max_blocks)),
        "master_max_pages": max(1, min(2000, master_max_pages)),
        "max_clients": max(1, min(5000, max_clients)),
        "purchase_details": purchase_details,
        "sales_details": sales_details,
    })
    if not run_ids:
        return RedirectResponse("/sincronizacao?error=nenhuma-execucao", status_code=303)
    return RedirectResponse("/sincronizacao?runs=" + ",".join(str(x) for x in run_ids), status_code=303)


@app.post("/sincronizacao/erpflex-forcar")
def force_erpflex_sync(
    request: Request,
    modules: list[str] = Form([]),
    start_date: str = Form(...),
    end_date: str = Form(...),
    max_blocks: int = Form(300),
    purchase_details: str | None = Form(None),
    sales_details: str | None = Form(None),
):
    """Reprocessa deliberadamente um período sem avançar/retroceder o cursor principal.

    O índice local de páginas é usado como atalho quando já conhece o período.
    Se ainda não conhece, o mesmo motor V7.8 localiza o intervalo e passa a
    alimentar o índice para as próximas execuções.
    """
    ordered_allowed = ["orders", "faturamento", "receber", "pagar", "compras", "despesas"]
    wanted = set(modules or [])
    selected = [m for m in ordered_allowed if m in wanted]
    if not selected:
        return RedirectResponse("/sincronizacao?error=selecione-modulos-forcar", status_code=303)
    try:
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        if d2 < d1:
            start_date, end_date = end_date, start_date
    except Exception:
        return RedirectResponse("/sincronizacao?error=periodo-invalido", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
    run_ids = start_sync_batch(cid, selected, {
        "mode": "force_period",
        "start_date": start_date,
        "end_date": end_date,
        "max_blocks": max(1, min(2000, max_blocks)),
        "purchase_details": purchase_details,
        "sales_details": sales_details,
    })
    if not run_ids:
        return RedirectResponse("/sincronizacao?error=nenhuma-execucao", status_code=303)
    return RedirectResponse("/sincronizacao?forced=1&runs=" + ",".join(str(x) for x in run_ids), status_code=303)


@app.post("/sincronizacao/nfstock")
def start_nfstock_sync(
    request: Request,
    start_date: str = Form(...),
    end_date: str = Form(...),
    max_pages: int = Form(100),
):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
    run_id = start_sync(cid, "NFSTOCK", "nfe", {"start_date": start_date, "end_date": end_date, "max_pages": max_pages})
    return RedirectResponse(f"/sincronizacao?run={run_id}", status_code=303)


@app.post("/sincronizacao/testar/{source}")
def test_connection(request: Request, source: str):
    source_key = source.lower()
    provider = ("ERPFLEX" if source_key == "erpflex" else
                ("ERPFLEX_V1" if source_key in {"erpflex-v1", "erpflex_v1", "v1"} else
                 ("NFSTOCK" if source_key == "nfstock" else ("SMTP" if source_key == "smtp" else ""))))
    if not provider:
        return JSONResponse({"error": "fonte inválida"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        try:
            if provider == "ERPFLEX":
                result = ERPFlexClient(get_erpflex_settings(db, cid)).test()
            elif provider == "ERPFLEX_V1":
                result = ERPFlexClient(get_erpflex_settings(db, cid)).test_v1()
            elif provider == "NFSTOCK":
                result = NFStockClient(get_nfstock_settings(db, cid)).test()
            else:
                cfg = get_smtp_settings(db, cid)
                server = _smtp_connect(cfg)
                try:
                    server.noop()
                finally:
                    try: server.quit()
                    except Exception: server.close()
                result = {"ok": True, "message": "Conexão SMTP autenticada com sucesso."}
            if provider in {"ERPFLEX", "ERPFLEX_V1", "NFSTOCK"}:
                msg = f"Conexão OK. {result}"
                mark_test_result(db, cid, provider, True, msg)
                db.commit()
            return JSONResponse(result)
        except Exception as e:
            if provider in {"ERPFLEX", "ERPFLEX_V1", "NFSTOCK"}:
                mark_test_result(db, cid, provider, False, str(e)); db.commit()
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.get("/api/sync/{run_id}")
def sync_status(request: Request, run_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        r = db.get(SyncRun, run_id)
        if not r or r.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        progress = db.get(SyncProgress, r.id)
        now = datetime.utcnow()
        return {
            "id": r.id, "source": r.source, "module": r.module, "status": r.status,
            "found": r.total_found, "processed": r.total_processed, "inserted": r.total_inserted,
            "updated": r.total_updated, "errors": r.total_errors,
            "step": r.current_step, "message": r.message,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "server_time": now.isoformat(),
            "progress": {
                "percent": round(float(progress.percent or 0.0), 1) if progress else (100.0 if r.status not in {"PENDENTE", "EM_EXECUCAO"} else 0.0),
                "phase": progress.phase if progress else None,
                "current": progress.current if progress else None,
                "total": progress.total if progress else None,
                "detail": progress.detail if progress else None,
                "heartbeat_at": progress.heartbeat_at.isoformat() if progress and progress.heartbeat_at else None,
                "stage_updated_at": progress.stage_updated_at.isoformat() if progress and progress.stage_updated_at else None,
            },
        }


DOCUMENT_PER_PAGE = {25, 50, 100, 250}

DOCUMENT_COLUMN_DEFS = {
    "faturamento": [
        ("number", "NF-e"), ("order_number", "Pedido"), ("customer", "Cliente"), ("products", "Produtos"), ("items", "Itens"),
        ("issue_date", "Emissão"), ("status_nf", "Situação NF-e"), ("payment_status", "Status cobrança"), ("payment", "Financeiro"),
        ("forecast_date", "Previsão/entrega"), ("total", "Valor"), ("carrier", "Transportadora"),
        ("city", "Município"), ("volumes", "Volumes"), ("access_key", "Chave NF-e"),
    ],
    "compras": [
        ("number", "NF"), ("supplier", "Fornecedor"), ("products", "Produtos"), ("items", "Itens"), ("issue_date", "Emissão"),
        ("series", "Série"), ("access_key", "Chave NF-e"), ("total_erpflex", "Valor ERPFlex"),
        ("total_nfstock", "Valor NF Stock"), ("payment_status", "Status pagamento"), ("status", "Conciliação"),
    ],
    "financeiro": [
        ("title_number", "Título"), ("nf_number", "NF-e"), ("order_number", "Pedido"),
        ("partner", "Cliente/Fornecedor"), ("issue_date", "Emissão"), ("due_date", "Vencimento"),
        ("bank", "Banco"), ("wallet", "Carteira"), ("value", "Valor"),
        ("contract_discount", "Desconto Contrato"), ("net_value", "Valor Líquido"), ("paid_value", "Pago"),
        ("balance", "Saldo"), ("status", "Status"), ("remittance", "Remessa gerada"),
    ],
}

DOCUMENT_DEFAULT_COLS = {
    "faturamento": ["number", "order_number", "customer", "products", "items", "issue_date", "status_nf", "payment_status", "payment", "total", "volumes"],
    "compras": ["number", "supplier", "products", "items", "issue_date", "total_erpflex", "payment_status", "status"],
    "financeiro": ["title_number", "nf_number", "order_number", "partner", "issue_date", "due_date", "bank", "wallet", "value", "contract_discount", "net_value", "balance", "remittance"],
}


def _module_pref(db, request: Request, company_id: int, view_key: str):
    ac = access_context(db, request)
    if not ac.user:
        return None
    return db.scalar(select(UserViewPreference).where(
        UserViewPreference.user_id == ac.user.id,
        UserViewPreference.company_id == company_id,
        UserViewPreference.view_key == view_key,
    ).limit(1))


def _module_view_settings(db, request: Request, company_id: int, module: str, cols: str, per_page: int, save_view: int):
    defs = DOCUMENT_COLUMN_DEFS[module]
    valid = dict(defs)
    pref = _module_pref(db, request, company_id, f"documentos:{module}:v2")
    pref_cols = []
    if pref and pref.columns_json:
        try:
            pref_cols = [x for x in json.loads(pref.columns_json) if x in valid]
        except Exception:
            pref_cols = []
    requested = [x for x in (cols or "").split(",") if x in valid]
    selected = requested or pref_cols or DOCUMENT_DEFAULT_COLS[module]
    # Exibe novos indicadores financeiros também para usuários com preferência salva de versões anteriores.
    if not requested and module in {"faturamento", "compras"} and "payment_status" in valid and "payment_status" not in selected:
        anchor = "payment" if module == "faturamento" else "status"
        pos = selected.index(anchor) if anchor in selected else len(selected)
        selected = selected[:pos] + ["payment_status"] + selected[pos:]
    if not requested and module == "financeiro":
        for new_col in ("contract_discount", "net_value"):
            if new_col not in selected:
                anchor = "balance" if "balance" in selected else "value"
                pos = selected.index(anchor) if anchor in selected else len(selected)
                selected = selected[:pos] + [new_col] + selected[pos:]
    pp = per_page if per_page in DOCUMENT_PER_PAGE else (pref.per_page if pref and pref.per_page in DOCUMENT_PER_PAGE else 50)
    if save_view and access_context(db, request).user:
        ac = access_context(db, request)
        if not pref:
            pref = UserViewPreference(user_id=ac.user.id, company_id=company_id, view_key=f"documentos:{module}:v2")
            db.add(pref)
        pref.columns_json = json.dumps(selected, ensure_ascii=False)
        pref.per_page = pp
        db.commit()
    return defs, selected, pp


def _date_from_text(value: str | None):
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except Exception:
            pass
    return None


def _period_bounds(period: str, date_from: str = "", date_to: str = ""):
    period = (period or "all").lower()
    if period not in {"all", "today", "week", "month", "custom"}:
        period = "all"
    today = date.today()
    start = end = None
    if period == "today":
        start = end = today
    elif period == "week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    elif period == "month":
        start = today.replace(day=1)
        if start.month == 12:
            nxt = start.replace(year=start.year + 1, month=1)
        else:
            nxt = start.replace(month=start.month + 1)
        end = nxt - timedelta(days=1)
    elif period == "custom":
        start = _date_from_text(date_from)
        end = _date_from_text(date_to)
        if start and not end:
            end = start
        if end and not start:
            start = end
        if start and end and start > end:
            start, end = end, start
    return period, start, end


def _apply_date_range(stmt, column, start, end):
    if start:
        stmt = stmt.where(column >= start.isoformat())
    if end:
        stmt = stmt.where(column <= end.isoformat())
    return stmt


def _period_label(period: str, start, end):
    labels = {"all": "Todos", "today": "Hoje", "week": "Semana", "month": "Mês", "custom": "Personalizado"}
    if start and end:
        return f"{labels.get(period, period)} · {start.strftime('%d/%m/%Y')} a {end.strftime('%d/%m/%Y')}"
    return labels.get(period, period)


def _page_urls(path: str, page: int, pages: int, params: dict):
    base = {k: v for k, v in params.items() if v not in (None, "", 0)}
    def make(p):
        q = dict(base); q["page"] = p
        return f"{path}?{urlencode(q)}"
    return make(max(1, page-1)) if page > 1 else None, make(min(pages, page+1)) if page < pages else None


def _load_raw_payload(db, raw_id: int | None):
    if not raw_id:
        return {}
    raw = db.get(RawRecord, raw_id)
    if not raw or not raw.payload_json:
        return {}
    try:
        return json.loads(raw.payload_json)
    except Exception:
        return {}


def _candidate_item_lists(node):
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
                found.append((str(key).lower(), value))
            found.extend(_candidate_item_lists(value))
    elif isinstance(node, list):
        for value in node[:20]:
            found.extend(_candidate_item_lists(value))
    return found


def _sales_items_from_payload(payload: dict):
    best, best_score = [], -1
    hints = ("item", "itens", "produto", "produtos", "detalhe", "detalhes")
    for key, values in _candidate_item_lists(payload):
        sample = values[:5]
        score = (8 if any(h in key for h in hints) else 0) + min(len(values), 10)
        for item in sample:
            keys = " ".join(str(k).lower() for k in item.keys())
            score += sum(3 for h in ("desc_produto", "descricao", "produto_id", "quant", "preco", "valor", "ncm", "cfop") if h in keys)
        if score > best_score:
            best, best_score = values, score
    rows = []
    for it in best:
        rows.append({
            "item_id": text(deep_find(it, ("item_id", "id_item", "id"))),
            "product_id": text(deep_find(it, ("produto_id", "id_produto", "product_id"))),
            "code": text(deep_find(it, ("codigo_produto", "cod_produto", "produto_codigo", "codigo", "code", "sku", "referencia"))),
            "description": text(deep_find(it, ("desc_produto", "descricao_produto", "produto_desc", "descricao_item", "descricao", "description", "produto", "nome"))),
            "ean": text(deep_find(it, ("EAN", "ean", "gtin", "codigo_barras", "cEAN"))),
            "ncm": text(deep_find(it, ("ncm", "NCM", "codigo_ncm"))),
            "cfop": text(deep_find(it, ("cfop", "CFOP", "cod_cfop"))),
            "unit": text(deep_find(it, ("unidade", "un", "unit", "ucom", "uCom"))),
            "qty": fnum(deep_find(it, ("quantidade", "qtd", "qty", "qtde", "qcom", "qCom"))),
            "unit_price": fnum(deep_find(it, ("preco_unitario", "valor_unitario", "unit_price", "vl_unitario", "preco", "vuncom", "vUnCom"))),
            "total": fnum(deep_find(it, ("preco_total_item", "valor_total", "total", "valor_item", "vprod", "vProd"))),
            "icms": fnum(deep_find(it, ("valor_icms", "icms", "vICMS"))),
            "ipi": fnum(deep_find(it, ("valor_ipi", "ipi", "vIPI"))),
        })
    return rows


def _catalog_product(db, cid: int, product_id: str = "", code: str = "", ean: str = ""):
    conds = []
    if product_id:
        conds.append(Product.erpflex_id == str(product_id))
    if code:
        conds.append(Product.code == str(code))
    if ean:
        conds.append(Product.ean == str(ean))
    if not conds:
        return None
    return db.scalar(select(Product).where(Product.company_id == cid, or_(*conds)).order_by(Product.id.desc()).limit(1))


def _enrich_item_from_catalog(db, cid: int, item: dict) -> dict:
    row = dict(item)
    product = _catalog_product(db, cid, text(row.get("product_id")), text(row.get("code")), text(row.get("ean")))
    if product:
        row["code"] = text(row.get("code")) or text(product.code)
        row["description"] = text(row.get("description")) or text(product.description)
        row["ean"] = text(row.get("ean")) or text(product.ean)
        row["ncm"] = text(row.get("ncm")) or text(product.ncm)
        row["unit"] = text(row.get("unit")) or text(product.unit)
    return row


def _persist_sales_invoice_items(db, cid: int, inv: SalesInvoice, payload: dict) -> int:
    items = [_enrich_item_from_catalog(db, cid, x) for x in _sales_items_from_payload(payload or {})]
    if not items:
        return 0
    db.query(SalesInvoiceItem).filter(SalesInvoiceItem.sales_invoice_id == inv.id).delete(synchronize_session=False)
    for item in items:
        db.add(SalesInvoiceItem(
            sales_invoice_id=inv.id,
            erpflex_item_id=text(item.get("item_id")) or None,
            product_id=text(item.get("product_id")) or None,
            product_code=text(item.get("code")) or None,
            ean=text(item.get("ean")) or None,
            description=text(item.get("description")) or "",
            ncm=text(item.get("ncm")) or None,
            cfop=text(item.get("cfop")) or None,
            unit=text(item.get("unit")) or None,
            qty=fnum(item.get("qty")), unit_price=fnum(item.get("unit_price")), total=fnum(item.get("total")),
            icms=fnum(item.get("icms")), ipi=fnum(item.get("ipi")),
        ))
    return len(items)


def _sales_invoice_detail_payload(db, cid: int, inv: SalesInvoice) -> dict:
    if not inv.erpflex_id:
        return {}
    raw = db.scalar(select(RawRecord).where(
        RawRecord.company_id == cid, RawRecord.source == "ERPFLEX",
        RawRecord.module == "faturamento_detalhe", RawRecord.external_id == str(inv.erpflex_id)
    ).order_by(RawRecord.id.desc()).limit(1))
    if not raw:
        return {}
    try:
        return json.loads(raw.payload_json or "{}")
    except Exception:
        return {}


def _save_raw_detail(db, cid: int, module: str, external_id: str, payload: dict) -> RawRecord:
    h = payload_hash(payload)
    raw = db.scalar(select(RawRecord).where(
        RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == module,
        RawRecord.external_id == str(external_id)
    ).limit(1))
    if not raw:
        raw = RawRecord(company_id=cid, source="ERPFLEX", module=module, external_id=str(external_id), record_hash=h, payload_json=safe_json(payload))
        db.add(raw); db.flush()
    else:
        raw.record_hash = h; raw.payload_json = safe_json(payload); raw.updated_at = datetime.utcnow()
    return raw



def _specific_nf_number(payload: dict | None) -> str:
    """Número fiscal real da NF-e. Nunca usa `documento`, que pode ser pedido/título."""
    if not payload:
        return ""
    value = deep_find(payload, (
        "nr_nfe", "nfe", "numero_nfe", "numero_nf", "numero_nota", "nota_fiscal", "SF2_NrNfe", "nf"
    ))
    raw = text(value).strip()
    if not raw:
        return ""
    # O campo fiscal da conta é numérico. Preserva zeros à esquerda, mas rejeita 0.
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits or int(digits or "0") <= 0:
        return ""
    # Se o valor original continha separadores/concatenações, o campo não é confiável como NF.
    if any(ch not in "0123456789" for ch in raw):
        return ""
    return raw


def _invoice_order_number(payload: dict | None) -> str:
    if not payload:
        return ""
    return text(deep_find(payload, ("documento", "numero_pedido", "pedido", "orcamento", "pedido_numero"))).strip()


def _invoice_status(payload: dict | None) -> dict:
    payload = payload or {}
    raw = text(deep_find(payload, ("status_nf", "status_nfe", "status_danfe", "situacao_nf", "situacao_nfe", "situacao", "status"))).strip()
    cancel_flag = deep_find(payload, ("cancelada", "cancelado", "nf_cancelada", "nfe_cancelada", "cancelamento"))
    cancel_text = text(cancel_flag).strip().lower()
    cancelled = ("cancel" in raw.lower()) or cancel_text in {"1", "s", "sim", "true", "cancelada", "cancelado"}
    state = "CANCELADA" if cancelled else "ATIVA"
    return {"state": state, "raw": raw or state, "cancelled": cancelled}


def _repair_sales_invoice_core(db, cid: int) -> int:
    """Repara versões antigas que usaram `documento` como NF e valor genérico como total."""
    changed = 0
    rows = db.execute(select(SalesInvoice, RawRecord).join(RawRecord, SalesInvoice.raw_record_id == RawRecord.id).where(
        SalesInvoice.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "faturamento"
    )).all()
    for inv, raw in rows:
        try:
            payload = json.loads(raw.payload_json or "{}")
        except Exception:
            continue
        nf = _specific_nf_number(payload)
        if nf and inv.number != nf:
            inv.number = nf; changed += 1
        elif not nf and inv.number:
            # Para registros ERPFlex sem nr_nfe real, não mantenha o antigo documento/pedido como NF.
            inv.number = None; changed += 1
        total = fnum(deep_find(payload, ("valor_nf", "valor_total_da_nota", "valor_total", "total_nf")))
        if total and abs(float(inv.total or 0) - total) > 0.005:
            inv.total = total; changed += 1
    if changed:
        db.flush()
    return changed


def _title_payload(db, title: FinancialTitle) -> dict:
    base = _load_raw_payload(db, title.raw_record_id) if title.raw_record_id else {}
    detail = _receivable_detail_payload(db, title) if title.kind == "RECEBER" else {}
    merged = dict(base or {})
    if detail:
        merged.update(detail)
    return merged


def _title_nf_number(payload: dict | None) -> str:
    # Usa a mesma extração fiscal restritiva do faturamento. Nunca usa `documento`,
    # pois nesta conta ele representa o pedido/referência comercial.
    return _specific_nf_number(payload)


def _title_faturamento_id(payload: dict | None) -> str:
    return text(deep_find(payload or {}, ("faturamento_id", "id_nota_saida", "id_faturamento"))).strip()


def _title_number(payload: dict | None, fallback: str = "") -> str:
    """Identificador do título. Não usa documento, pois nesta conta documento representa o pedido."""
    value = deep_find(payload or {}, (
        "numero_titulo", "titulo_numero", "titulo", "nr_titulo", "num_titulo",
        "id_titulo", "titulo_id", "id_registro_titulos_receber"
    ))
    return text(value).strip() or text(fallback).strip()


def _title_order_number(payload: dict | None, stored_document: str = "") -> str:
    """Pedido/documento comercial separado do número fiscal e do número do título."""
    value = deep_find(payload or {}, ("documento", "numero_pedido", "pedido", "pedido_numero"))
    return text(value).strip() or text(stored_document).strip()


def _wallets_from_boleto_options(payload) -> dict[tuple[str, str], str]:
    """Extrai nomes de carteiras do endpoint comprovado /api_v2/boleto/options."""
    out: dict[tuple[str, str], str] = {}
    def local(node: dict, names: tuple[str, ...]):
        lowered = {str(k).lower(): v for k, v in node.items()}
        for name in names:
            v = lowered.get(name.lower())
            if v not in (None, "", [], {}):
                return v
        return None
    def walk(node, bank_ctx: str = "", wallet_ctx: bool = False):
        if isinstance(node, dict):
            bank_here = text(local(node, ("id_banco","banco_id","idBanco","bank_id"))).strip() or bank_ctx
            wid = text(local(node, ("id_carteira","carteira_id","idCarteira","wallet_id","value"))).strip()
            label = text(local(node, ("carteira_desc","nome_carteira","descricao_carteira","carteira","label","text","nome","descricao"))).strip()
            if wallet_ctx and wid and label and label != wid:
                out[(bank_here, wid)] = label
                out.setdefault(("", wid), label)
            for key, child in node.items():
                lk = str(key).lower()
                walk(child, bank_here, wallet_ctx or "carteir" in lk or "wallet" in lk)
        elif isinstance(node, list):
            for child in node:
                walk(child, bank_ctx, wallet_ctx)
    walk(payload)
    return out


def _refresh_boleto_options(db, client: ERPFlexClient, cid: int) -> int:
    try:
        payload = client.boleto_options()
    except Exception:
        return 0
    if payload in (None, "", [], {}):
        return 0
    _save_raw_detail(db, cid, "boleto_options", "default", payload)
    return len(_wallets_from_boleto_options(payload))


def _receivable_boleto_ids(db, title: FinancialTitle) -> dict:
    payload = _title_payload(db, title)
    detail = _receivable_detail_payload(db, title)
    id_registro = text(deep_find(detail, ("id_registro_titulos_receber", "idRegistro"))).strip()
    if not id_registro:
        # Fallback validado no Analytics V7.8 desta conta: id do Título V1.
        id_registro = text(deep_find(detail, ("id",))).strip()
    bank_id = text(deep_find(detail, ("id_banco","banco_id","idBanco"))).strip() or text(deep_find(payload, ("id_banco","banco_id","idBanco"))).strip()
    wallet_id = text(deep_find(detail, ("id_carteira","carteira_id","idCarteira"))).strip() or text(deep_find(payload, ("id_carteira","carteira_id","idCarteira"))).strip()
    return {
        "id_registro": id_registro, "bank_id": bank_id, "wallet_id": wallet_id,
        "numero_boleto": text(deep_find(detail, ("numero_boleto",))).strip(),
        "linha_digitavel": text(deep_find(detail, ("linha_digitavel","linhaDigital"))).strip(),
    }


def _boleto_status(db, title: FinancialTitle) -> tuple[str, str]:
    """Status operacional do boleto. Saldo tem prioridade para evitar falso `Pago`."""
    if title.partner_id:
        rule = db.scalar(select(CollectionCustomerRule).where(
            CollectionCustomerRule.company_id == title.company_id,
            CollectionCustomerRule.partner_id == title.partner_id,
            CollectionCustomerRule.has_collection_contract == True
        ).limit(1))
        if rule:
            return "CONTRATO", "Contrato de cobrança"
    value = max(0.0, float(title.value or 0))
    paid = max(0.0, float(title.paid_value or 0))
    balance = max(0.0, value - paid)
    # Data de baixa/status textual isolados não bastam: alguns retornos antigos trazem
    # esses campos mesmo com saldo em aberto. Pago somente quando o valor está liquidado.
    if value > 0 and balance <= 0.005:
        return "PAGO", "Pago"
    if _cached_boleto_html(db, title):
        return "DISPONIVEL", "Disponível"
    ids = _receivable_boleto_ids(db, title)
    if ids.get("numero_boleto") or ids.get("linha_digitavel"):
        return "DISPONIVEL", "Disponível"
    if ids.get("id_registro") and ids.get("bank_id") and ids.get("wallet_id") and ids.get("wallet_id") != "0":
        return "PRONTO", "Pronto para gerar"
    return "INDISPONIVEL", "Indisponível"


def _payment_status(title: FinancialTitle) -> tuple[str, str]:
    """Status financeiro normalizado para contas a pagar/receber sem inventar estado da API."""
    value = max(0.0, float(title.value or 0))
    paid = max(0.0, float(title.paid_value or 0))
    balance = max(0.0, value - paid)
    raw = (title.status or "").strip().lower()
    if any(x in raw for x in ("cancel", "estorn")):
        return "CANCELADO", "Cancelado"
    if value > 0 and balance <= 0.005:
        return "PAGO", "Pago" if title.kind == "PAGAR" else "Recebido"
    if paid > 0.005 and balance > 0.005:
        return "PARCIAL", "Parcial"
    today = date.today().isoformat()
    due = str(title.due_date or "")[:10]
    if due and due < today and balance > 0.005:
        return "VENCIDO", "Vencido"
    return "ABERTO", "Em aberto"


def _unique_invoice_by_order(db, cid: int, order_number: str, kind: str):
    """Fallback seguro: pedido exato + único, pesquisando primeiro apenas raws que contêm a referência."""
    target = text(order_number).strip()
    if not target:
        return None
    target_norm = target.lstrip("0") or "0"
    if kind == "RECEBER":
        q = (select(SalesInvoice, RawRecord)
             .join(RawRecord, SalesInvoice.raw_record_id == RawRecord.id)
             .where(SalesInvoice.company_id == cid, RawRecord.payload_json.ilike(f"%{target}%")))
    else:
        q = (select(PurchaseInvoice, RawRecord)
             .join(RawRecord, PurchaseInvoice.erpflex_raw_id == RawRecord.id)
             .where(PurchaseInvoice.company_id == cid, RawRecord.payload_json.ilike(f"%{target}%")))
    matches = []
    for inv, raw in db.execute(q).all():
        try:
            payload = json.loads(raw.payload_json or "{}")
        except Exception:
            payload = {}
        ref = _invoice_order_number(payload)
        if ref and (ref == target or (ref.lstrip("0") or "0") == target_norm):
            matches.append(inv)
            if len(matches) > 1:
                return None
    return matches[0] if len(matches) == 1 else None


def _sales_invoice_xml_for_title(db, cid: int, title: FinancialTitle) -> tuple[str, str]:
    """Retorna XML de saída somente quando ele já existe nos dados locais/retornos armazenados."""
    module, inv = _linked_invoice_for_title(db, cid, title)
    if module != "faturamento" or not inv:
        return "", ""
    payload = _sales_invoice_detail_payload(db, cid, inv) or {}
    value = deep_find(payload, ("xml", "xml_nfe", "nfe_xml", "conteudoXml", "conteudo_xml", "arquivoXml", "arquivo_xml"))
    xml_text = text(value).strip()
    if not xml_text.startswith("<"):
        xml_text = ""
    filename = f"NFe_{inv.number or inv.access_key or inv.id}.xml" if xml_text else ""
    return xml_text, filename


def _cached_boleto_html(db, title: FinancialTitle) -> str:
    raw = db.scalar(select(RawRecord).where(
        RawRecord.company_id == title.company_id, RawRecord.source == "ERPFLEX",
        RawRecord.module == "boleto_html", RawRecord.external_id == str(title.erpflex_id)
    ).order_by(RawRecord.id.desc()).limit(1))
    if not raw:
        return ""
    try:
        payload = json.loads(raw.payload_json or "{}")
        return str(payload.get("html") or "")
    except Exception:
        return ""


def _fetch_boleto_html(db, cid: int, title: FinancialTitle, client: ERPFlexClient, force: bool = False) -> tuple[str, dict]:
    html = "" if force else _cached_boleto_html(db, title)
    detail = _receivable_detail_payload(db, title)
    if not detail:
        detail = client.receivable_title_detail(title.erpflex_id) or {}
        if detail:
            bank_names, wallet_names = _finance_maps(db, cid)
            _save_receivable_detail(db, title, detail, bank_names, wallet_names)
    _refresh_bank_catalog(db, client, cid)
    _refresh_boleto_options(db, client, cid)
    bank_names, wallet_names = _finance_maps(db, cid)
    _save_receivable_detail(db, title, detail, bank_names, wallet_names)
    ids = _receivable_boleto_ids(db, title)
    if not html:
        if not ids["id_registro"] or not ids["bank_id"] or not ids["wallet_id"] or ids["wallet_id"] == "0":
            raise RuntimeError("O ERPFlex não forneceu idRegistro, banco e carteira necessários para gerar o boleto.")
        html = client.boleto_html(ids["id_registro"], ids["bank_id"], ids["wallet_id"])
        _save_raw_detail(db, cid, "boleto_html", str(title.erpflex_id), {"html": html, **ids})
    return html, ids


def _customer_email_for_title(db, cid: int, title: FinancialTitle, client: ERPFlexClient | None = None) -> str:
    partner = db.get(Partner, title.partner_id) if title.partner_id else None
    payload = _title_payload(db, title)
    direct = text(deep_find(payload, ("email_cobranca", "email", "email_financeiro"))).strip()
    if direct:
        return direct
    customer_id = (partner.erpflex_id if partner else "") or text(deep_find(payload, ("cliente_id","id_cliente"))).strip()
    if client and customer_id:
        try:
            detail = client.customer_detail(customer_id) or {}
            _save_raw_detail(db, cid, "customer_detail", customer_id, detail)
            return text(deep_find(detail, ("email_cobranca","email","email_financeiro"))).strip()
        except Exception:
            pass
    return ""


def _remittance_status(db, title: FinancialTitle) -> tuple[str, str]:
    """Indica remessa somente por campos efetivamente presentes nos payloads sincronizados."""
    payload = _title_payload(db, title) or {}
    value = deep_find(payload, (
        "remessa_gerada", "gerou_remessa", "arquivo_remessa_gerado", "arquivo_remessa",
        "nome_arquivo_remessa", "remessa", "enviado_remessa"
    ))
    if value in (None, "", [], {}):
        return "NAO", "Não"
    if isinstance(value, bool):
        return ("SIM", "Sim") if value else ("NAO", "Não")
    txt = text(value).strip().lower()
    if txt in {"0", "false", "nao", "não", "n", "pendente"}:
        return "NAO", "Não"
    return "SIM", "Sim"


def _collection_contract_map(db, cid: int, partner_ids: list[int]) -> dict[int, bool]:
    if not partner_ids:
        return {}
    rows = db.execute(select(CollectionCustomerRule.partner_id, CollectionCustomerRule.has_collection_contract).where(
        CollectionCustomerRule.company_id == cid, CollectionCustomerRule.partner_id.in_(partner_ids)
    )).all()
    return {int(pid): bool(flag) for pid, flag in rows}


def _collection_contract_rule_map(db, cid: int, partner_ids: list[int]) -> dict[int, dict]:
    if not partner_ids:
        return {}
    rows = db.scalars(select(CollectionCustomerRule).where(
        CollectionCustomerRule.company_id == cid, CollectionCustomerRule.partner_id.in_(partner_ids)
    )).all()
    return {int(r.partner_id): {
        "has_contract": bool(r.has_collection_contract),
        "discount_percent": max(0.0, min(float(r.contract_discount_percent or 0), 100.0)),
        "discount_application": str(r.contract_discount_application or "FINANCEIRO").upper(),
    } for r in rows}


def _collection_config(db, cid: int) -> CollectionAutomationConfig:
    cfg = db.scalar(select(CollectionAutomationConfig).where(CollectionAutomationConfig.company_id == cid).limit(1))
    if not cfg:
        cfg = CollectionAutomationConfig(company_id=cid, active=False, days_before_due=3, include_overdue=True, resend_interval_hours=24)
        db.add(cfg); db.flush()
    return cfg


def _run_automatic_collection_company(cid: int) -> dict:
    sent = failed = skipped = 0
    with SessionLocal() as db:
        cfg = _collection_config(db, cid)
        if not cfg.active:
            return {"sent":0,"failed":0,"skipped":0}
        smtp = get_smtp_settings(db, cid)
        if not smtp.get("active") or not smtp.get("host") or not smtp.get("from_email"):
            return {"sent":0,"failed":0,"skipped":0}
        today = date.today()
        cutoff = today + timedelta(days=max(0, int(cfg.days_before_due or 0)))
        titles = db.scalars(select(FinancialTitle).where(
            FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER"
        ).order_by(FinancialTitle.due_date, FinancialTitle.id)).all()
        partner_ids = [t.partner_id for t in titles if t.partner_id]
        contracts = _collection_contract_map(db, cid, partner_ids)
        settings = get_erpflex_settings(db, cid)
        with ERPFlexClient(settings) as client:
            for title in titles:
                balance = max(0.0, float(title.value or 0)-float(title.paid_value or 0))
                if balance <= 0.005 or contracts.get(title.partner_id, False):
                    skipped += 1; continue
                due = _date_from_text(title.due_date)
                if not due or due > cutoff or (due < today and not cfg.include_overdue):
                    skipped += 1; continue
                last = db.scalar(select(CollectionSendLog).where(
                    CollectionSendLog.company_id == cid, CollectionSendLog.financial_title_id == title.id,
                    CollectionSendLog.status == "ENVIADO"
                ).order_by(CollectionSendLog.sent_at.desc()).limit(1))
                if last and last.sent_at and last.sent_at > datetime.utcnow()-timedelta(hours=max(1,int(cfg.resend_interval_hours or 24))):
                    skipped += 1; continue
                try:
                    recipient = _customer_email_for_title(db, cid, title, client)
                    if not recipient or "@" not in recipient:
                        raise RuntimeError("Cliente sem e-mail de cobrança disponível.")
                    html, _ids = _fetch_boleto_html(db, cid, title, client, force=False)
                    display = _financial_display(db, title, db.get(Partner, title.partner_id) if title.partner_id else None)
                    nf = display.get("nf_number") or ""
                    xml_text, xml_filename = _sales_invoice_xml_for_title(db, cid, title)
                    subject = (cfg.subject_template or "Cobrança - título {titulo} - vencimento {vencimento}").format(
                        titulo=display.get("title_number") or title.erpflex_id, vencimento=title.due_date or "", nf=nf
                    )
                    body = (cfg.body_template or "Prezados,\n\nSegue boleto referente ao título {titulo}, vencimento {vencimento}, no valor de R$ {valor:.2f}.\n\nAtenciosamente.").format(
                        titulo=display.get("title_number") or title.erpflex_id, vencimento=title.due_date or "", valor=balance, nf=nf
                    )
                    filename = f"boleto_{title.erpflex_id}.html"
                    _smtp_send_boleto(smtp, recipient, subject, body, html, filename, xml_text, xml_filename)
                    db.add(CollectionSendLog(company_id=cid, financial_title_id=title.id, recipient=recipient, trigger_type="AUTO", status="ENVIADO", message=f"NF-e {nf}" if nf else None))
                    db.commit(); sent += 1
                except Exception as exc:
                    db.rollback()
                    db.add(CollectionSendLog(company_id=cid, financial_title_id=title.id, trigger_type="AUTO", status="ERRO", message=str(exc)[:1000]))
                    db.commit(); failed += 1
    return {"sent":sent,"failed":failed,"skipped":skipped}


_collection_worker_started = False
def _collection_worker():
    while True:
        try:
            with SessionLocal() as db:
                companies = db.scalars(select(Company.id).where(Company.active == True)).all()
            for cid in companies:
                _run_automatic_collection_company(int(cid))
        except Exception:
            pass
        time.sleep(3600)


def _invoice_payment_map(db, cid: int, invoices: list[SalesInvoice]) -> dict[int, dict]:
    result = {inv.id: {"titles": [], "summary": {"count":0,"total":0.0,"paid":0.0,"balance":0.0,"next_due":"","banks":[],"wallets":[]}} for inv in invoices}
    if not invoices:
        return result
    by_fid = {str(inv.erpflex_id): inv.id for inv in invoices if inv.erpflex_id}
    by_nf = {(str(inv.number).lstrip("0") or "0"): inv.id for inv in invoices if inv.number}
    order_refs: dict[str, list[int]] = {}
    for inv in invoices:
        ref = _invoice_order_number(_load_raw_payload(db, inv.raw_record_id))
        if ref:
            order_refs.setdefault(ref.lstrip("0") or "0", []).append(inv.id)
    titles = db.scalars(select(FinancialTitle).where(FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER")).all()
    bank_names, wallet_names = _finance_maps(db, cid)
    for title in titles:
        payload = _title_payload(db, title)
        fid = _title_faturamento_id(payload)
        nf = _title_nf_number(payload)
        inv_id = by_fid.get(fid) if fid else None
        if not inv_id and nf:
            inv_id = by_nf.get(nf.lstrip("0") or "0")
        if not inv_id:
            order = _title_order_number(payload, title.document or "")
            ids = order_refs.get(order.lstrip("0") or "0", []) if order else []
            if len(ids) == 1:
                inv_id = ids[0]
        if not inv_id:
            continue
        partner = db.get(Partner, title.partner_id) if title.partner_id else None
        disp = _financial_display(db, title, partner, bank_names, wallet_names)
        balance = max(0.0, float(title.value or 0) - float(title.paid_value or 0))
        entry = {"title": title, "display": disp, "payload": payload, "nf_number": nf, "balance": balance}
        result[inv_id]["titles"].append(entry)
    for inv_id, block in result.items():
        titles = block["titles"]
        due = sorted([x["title"].due_date for x in titles if x["title"].due_date])
        banks=[]; wallets=[]
        for x in titles:
            b=x["display"].get("bank"); w=x["display"].get("wallet")
            if b and b not in banks: banks.append(b)
            if w and w not in wallets: wallets.append(w)
        total_value = sum(float(x["title"].value or 0) for x in titles)
        paid_value = sum(float(x["title"].paid_value or 0) for x in titles)
        balance_value = sum(float(x["balance"] or 0) for x in titles)
        if not titles:
            pay_status = "SEM TÍTULO"
        elif balance_value <= 0.005:
            pay_status = "PAGO"
        elif paid_value > 0.005:
            pay_status = "PARCIAL"
        else:
            pay_status = "EM ABERTO"
        block["summary"] = {
            "count": len(titles), "total": total_value,
            "paid": paid_value, "balance": balance_value, "status": pay_status,
            "next_due": due[0] if due else "", "banks": banks, "wallets": wallets,
            "code": "PAGO" if pay_status=="PAGO" else "PARCIAL" if pay_status=="PARCIAL" else "ABERTO" if pay_status=="EM ABERTO" else "SEM_TITULO",
        }
    return result


def _purchase_payment_map(db, cid: int, invoices: list[PurchaseInvoice]) -> dict[int, dict]:
    result = {inv.id: {"titles": [], "summary": {"count":0,"total":0.0,"paid":0.0,"balance":0.0,"status":"SEM TÍTULO"}} for inv in invoices}
    if not invoices:
        return result
    wanted = {inv.id for inv in invoices}
    titles = db.scalars(select(FinancialTitle).where(FinancialTitle.company_id == cid, FinancialTitle.kind == "PAGAR")).all()
    for title in titles:
        module, inv = _linked_invoice_for_title(db, cid, title)
        if module != "compras" or not inv or inv.id not in wanted:
            continue
        result[inv.id]["titles"].append(title)
    for inv_id, block in result.items():
        titles = block["titles"]
        total = sum(float(t.value or 0) for t in titles)
        paid = sum(float(t.paid_value or 0) for t in titles)
        balance = sum(max(0.0, float(t.value or 0)-float(t.paid_value or 0)) for t in titles)
        if not titles: code,label = "SEM_TITULO", "Sem título"
        elif balance <= 0.005: code,label = "PAGO", "Pago"
        elif paid > 0.005: code,label = "PARCIAL", "Parcial"
        elif any(_payment_status(t)[0] == "VENCIDO" for t in titles): code,label = "VENCIDO", "Vencido"
        else: code,label = "ABERTO", "Em aberto"
        block["summary"] = {"count":len(titles),"total":total,"paid":paid,"balance":balance,"status":label,"code":code}
    return result

def _product_summary(items, limit: int = 2):
    names = []
    for it in items or []:
        name = text((it.get("description") if isinstance(it, dict) else getattr(it, "description", "")) or
                    (it.get("produto") if isinstance(it, dict) else ""))
        if name and name not in names:
            names.append(name)
    shown = names[:limit]
    summary = " · ".join(shown)
    if len(names) > limit:
        summary += f" · +{len(names)-limit}"
    return {"count": len(items or []), "summary": summary or "Itens não disponíveis"}


def _invoice_order_refs(payload: dict) -> list[str]:
    refs: list[str] = []
    for name in ("orcamento_id", "id_orcamento", "pedido_id", "id_pedido", "orcamento", "solicitacao_id", "id_solicitacao"):
        value = text(deep_find(payload or {}, (name,)))
        if value and value not in refs:
            refs.append(value)
    return refs


def _order_payload_candidates(db, cid: int, refs: list[str]):
    """Retorna detalhes/resumos locais de pedidos sem inventar vínculo por cliente/data."""
    seen = set()
    for ref in refs:
        # Primeiro, detalhes individuais já consultados pela API documentada.
        raws = db.scalars(select(RawRecord).where(
            RawRecord.company_id == cid, RawRecord.source == "ERPFLEX",
            RawRecord.module == "order_detail", RawRecord.external_id == str(ref)
        ).order_by(RawRecord.id.desc()).limit(3)).all()
        for raw in raws:
            if raw.id in seen: continue
            seen.add(raw.id)
            try: yield json.loads(raw.payload_json or "{}")
            except Exception: pass

        # Depois o pedido sincronizado na base central.
        order = db.scalar(select(SalesOrder).where(
            SalesOrder.company_id == cid, or_(SalesOrder.erpflex_id == str(ref), SalesOrder.number == str(ref))
        ).order_by(SalesOrder.id.desc()).limit(1))
        if order and order.raw_record_id and order.raw_record_id not in seen:
            seen.add(order.raw_record_id)
            yield _load_raw_payload(db, order.raw_record_id)

        # Compatibilidade com registros antigos cujo external_id foi salvo com outro identificador.
        raws = db.scalars(select(RawRecord).where(
            RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "orders",
            RawRecord.payload_json.ilike(f"%{ref}%")
        ).order_by(RawRecord.id.desc()).limit(20)).all()
        for raw in raws:
            if raw.id in seen: continue
            seen.add(raw.id)
            try:
                rp = json.loads(raw.payload_json or "{}")
            except Exception:
                continue
            ids = {text(deep_find(rp, (name,))) for name in ("id", "solicitacao_id", "pedido_id", "id_solicitacao", "numero_pedido", "pedido", "codigo")}
            ids.discard("")
            if str(ref) in ids:
                yield rp


def _refresh_bank_catalog(db, client: ERPFlexClient, cid: int) -> int:
    """Atualiza /api/bancos/ (endpoint comprovado no V7.8) e preserva os campos SA6_* reais."""
    try:
        rows = client.banks()
    except Exception:
        return 0
    saved = 0
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        bid = text(deep_find(rec, ("SA6_ID", "id", "banco_id", "id_banco", "SA6_Codigo", "codigo")))
        if not bid:
            continue
        _save_raw_detail(db, cid, "banks", bid, rec)
        saved += 1
    return saved


def _hydrate_sales_invoice_items(db, cid: int, inv: SalesInvoice, client: ERPFlexClient | None = None) -> tuple[int, str]:
    """Garante itens da NF usando somente fontes comprovadas.

    Ordem: itens já persistidos -> itens no faturamento -> pedido local ->
    GET /api/venda/solicitacao/{id} (endpoint oficial documentado).
    Nunca consulta /api_v2/faturamento/itens/{id}, que não está validado.
    """
    stored = db.scalars(select(SalesInvoiceItem).where(SalesInvoiceItem.sales_invoice_id == inv.id)).all()
    if stored:
        return len(stored), "faturamento_api"
    payload = _load_raw_payload(db, inv.raw_record_id)
    count = _persist_sales_invoice_items(db, cid, inv, payload)
    if count:
        return count, "faturamento"
    refs = _invoice_order_refs(payload)
    for rp in _order_payload_candidates(db, cid, refs):
        items = _sales_items_from_payload(rp)
        if items:
            count = _persist_sales_invoice_items(db, cid, inv, {"itens": items})
            if count:
                return count, "pedido"
    if client:
        for ref in refs:
            try:
                detail = client.order_detail(ref)
            except Exception:
                detail = None
            if not detail:
                continue
            _save_raw_detail(db, cid, "order_detail", str(ref), detail)
            items = _sales_items_from_payload(detail)
            if items:
                count = _persist_sales_invoice_items(db, cid, inv, {"itens": items})
                if count:
                    return count, "pedido_api"
    return 0, "sem_itens"


def _sales_items_with_fallback(db, cid: int, inv: SalesInvoice, payload: dict):
    stored = db.scalars(select(SalesInvoiceItem).where(SalesInvoiceItem.sales_invoice_id == inv.id).order_by(SalesInvoiceItem.id)).all()
    if stored:
        return stored, "faturamento_api"
    items = _sales_items_from_payload(payload or {})
    if items:
        return [_enrich_item_from_catalog(db, cid, x) for x in items], "faturamento"
    for rp in _order_payload_candidates(db, cid, _invoice_order_refs(payload or {})):
        order_items = _sales_items_from_payload(rp)
        if order_items:
            return [_enrich_item_from_catalog(db, cid, x) for x in order_items], "pedido"
    return [], "sem_itens"


def _purchase_items_display(db, inv: PurchaseInvoice):
    """Retorna os itens da compra priorizando a fonte fiscal (XML da NF-e).

    Também repara registros antigos que foram sobrescritos por um bloco genérico
    do ERPFlex e acabaram mostrando a natureza da operação como descrição do item.
    """
    if inv.xml_text:
        try:
            company = db.get(Company, inv.company_id)
            parsed = parse_nfe(inv.xml_text, (company.cnpj if company else "") or "")
            xml_items = parsed.get("items") or []
            if xml_items:
                stored = db.scalars(select(PurchaseItem).where(PurchaseItem.purchase_invoice_id == inv.id).order_by(PurchaseItem.id)).all()
                def signature(rows):
                    return [(text(getattr(r, "product_code", "")), text(getattr(r, "description", "")), round(fnum(getattr(r, "qty", 0)), 6), round(fnum(getattr(r, "total", 0)), 2)) for r in rows]
                xml_sig = [(text(x.get("product_code")), text(x.get("description")), round(fnum(x.get("qty")), 6), round(fnum(x.get("total")), 2)) for x in xml_items]
                if signature(stored) != xml_sig:
                    for idx, x in enumerate(xml_items):
                        if idx < len(stored):
                            item = stored[idx]
                        else:
                            item = PurchaseItem(purchase_invoice_id=inv.id)
                            db.add(item)
                        item.product_code = text(x.get("product_code")) or None
                        item.ean = text(x.get("ean")) or None
                        item.description = text(x.get("description"))
                        item.ncm = text(x.get("ncm")) or None
                        item.cfop = text(x.get("cfop")) or None
                        item.unit = text(x.get("unit")) or None
                        item.qty = fnum(x.get("qty")); item.unit_price = fnum(x.get("unit_price")); item.total = fnum(x.get("total"))
                        item.icms = fnum(x.get("icms")); item.icms_st = fnum(x.get("icms_st")); item.ipi = fnum(x.get("ipi"))
                        item.pis = fnum(x.get("pis")); item.cofins = fnum(x.get("cofins"))
                    for extra in stored[len(xml_items):]:
                        db.delete(extra)
                    db.flush()
                    stored = db.scalars(select(PurchaseItem).where(PurchaseItem.purchase_invoice_id == inv.id).order_by(PurchaseItem.id)).all()
                return stored, _product_summary(stored)
        except Exception:
            pass

    rows = db.scalars(select(PurchaseItem).where(PurchaseItem.purchase_invoice_id == inv.id).order_by(PurchaseItem.id)).all()
    if rows:
        changed = False
        for r in rows:
            prod = _catalog_product(db, inv.company_id, text(r.product_code), text(r.product_code), text(r.ean))
            # Se houver cadastro central, ele é mais confiável que descrições genéricas
            # vindas do cabeçalho/detalhe de compra (ex.: "Estoque").
            generic = text(r.description).strip().lower() in {"estoque", "compra", "compras", "produto", "item"}
            if prod and prod.description and (not r.description or generic):
                r.description = prod.description; changed = True
                r.ean = r.ean or prod.ean; r.ncm = r.ncm or prod.ncm; r.unit = r.unit or prod.unit
        if changed: db.flush()
        return rows, _product_summary(rows)
    payload = _load_raw_payload(db, inv.erpflex_raw_id)
    parsed = [_enrich_item_from_catalog(db, inv.company_id, x) for x in _sales_items_from_payload(payload)] if payload else []
    return parsed, _product_summary(parsed)


def _persist_purchase_items(db, inv: PurchaseInvoice, payload: dict) -> int:
    # Havendo XML, o item fiscal é reparado/lido do XML e não deve ser substituído
    # por uma estrutura genérica do detalhe de compras do ERP.
    if inv.xml_text:
        rows, _info = _purchase_items_display(db, inv)
        return len(rows)
    raw_items = _purchase_items_from_record(payload or {})
    if not raw_items: return 0
    db.query(PurchaseItem).filter(PurchaseItem.purchase_invoice_id == inv.id).delete(synchronize_session=False)
    for raw_item in raw_items:
        item = {
            "product_id": text(_purchase_item_value(raw_item, ("produto_id", "id_produto", "product_id"))),
            "code": text(_purchase_item_value(raw_item, ("codigo_produto", "produto_codigo", "codigo", "sku", "referencia"))),
            "ean": text(_purchase_item_value(raw_item, ("EAN", "ean", "gtin", "codigo_barras", "cEAN"))),
            "description": text(_purchase_item_value(raw_item, ("desc_produto", "descricao_produto", "descricao_item", "produto_desc", "descricao", "description", "nome", "xProd"))),
            "ncm": text(_purchase_item_value(raw_item, ("ncm", "NCM"))), "cfop": text(_purchase_item_value(raw_item, ("cfop", "CFOP"))),
            "unit": text(_purchase_item_value(raw_item, ("unidade", "unit", "uCom"))),
        }
        item = _enrich_item_from_catalog(db, inv.company_id, item)
        product_code = item["code"] or item["product_id"] or None
        db.add(PurchaseItem(
            purchase_invoice_id=inv.id, product_code=product_code, ean=item["ean"] or None, description=item["description"] or "",
            ncm=item["ncm"] or None, cfop=item["cfop"] or None, unit=item["unit"] or None,
            qty=fnum(_purchase_item_value(raw_item, ("quantidade", "qtd", "qCom"))),
            unit_price=fnum(_purchase_item_value(raw_item, ("preco_unitario", "valor_unitario", "vUnCom", "unitario"))),
            total=fnum(_purchase_item_value(raw_item, ("preco_total_item", "valor_item", "valor_total", "total", "vProd"))),
            icms=fnum(_purchase_item_value(raw_item, ("valor_icms", "icms", "vICMS"))),
            icms_st=fnum(_purchase_item_value(raw_item, ("valor_icmsst", "icms_st", "vICMSST"))),
            ipi=fnum(_purchase_item_value(raw_item, ("valor_ipi", "ipi", "vIPI"))),
            pis=fnum(_purchase_item_value(raw_item, ("valor_pis", "pis", "vPIS"))),
            cofins=fnum(_purchase_item_value(raw_item, ("valor_cofins", "cofins", "vCOFINS"))),
        ))
    return len(raw_items)


def _wallets_from_bank_payload(payload: dict, bank_id: str) -> dict[tuple[str,str], str]:
    result = {}
    def walk(node, carteira_context=False):
        if isinstance(node, dict):
            for key, child in node.items():
                ctx = carteira_context or ("carteir" in str(key).lower())
                if ctx and isinstance(child, (dict,list)):
                    walk(child, True)
            if carteira_context:
                wid = text(deep_find(node, ("id_carteira", "carteira_id", "idCarteira", "SA6_Carteira", "id")))
                label = text(deep_find(node, ("nome_carteira", "carteira_desc", "nome", "descricao", "codigo", "carteira")))
                if wid and label and label != wid:
                    result[(bank_id, wid)] = label
        elif isinstance(node, list):
            for child in node: walk(child, carteira_context)
    walk(payload, False)
    return result


def _finance_maps(db, cid: int):
    """Resolve IDs de banco/carteira usando todos os nós persistidos, não só o primeiro.

    O retorno de /api/bancos/ pode vir como lista/envelope e versões antigas usavam
    deep_find sobre o envelope inteiro, o que podia registrar apenas um banco.
    """
    bank_names: dict[str,str] = dict(VERIFIED_BANK_NAMES)
    wallet_names: dict[tuple[str,str],str] = {}
    raws = db.scalars(select(RawRecord).where(
        RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module.in_(["banks", "bank_detail", "boleto_options"])
    )).all()

    def scalar(node, names):
        if not isinstance(node, dict):
            return ""
        lower={str(k).lower():v for k,v in node.items()}
        for name in names:
            val=lower.get(str(name).lower())
            if val not in (None,"",[],{}):
                if isinstance(val, dict):
                    val=deep_find(val,("descricao","nome","name","codigo","id"))
                return text(val).strip()
        return ""

    def walk_banks(node):
        if isinstance(node, dict):
            bid=scalar(node,("SA6_ID","id_banco","banco_id","idBanco"))
            code=scalar(node,("SA6_Codigo","codigo_banco","codigoBanco"))
            name=scalar(node,("SA6_Desc","banco_desc","nome_banco","descricao_banco"))
            # Em detalhes de banco, campos genéricos id/codigo/nome também são válidos.
            if not bid and any(str(k).lower() in {"sa6_desc","nome_banco","banco_desc"} for k in node):
                bid=scalar(node,("id","codigo"))
            if not name and bid:
                name=scalar(node,("nome","descricao","banco"))
            if bid and name and not name.lower().startswith("banco "):
                bank_names[bid]=name
            if code and name and not name.lower().startswith("banco "):
                bank_names.setdefault(code,name)
            for child in node.values():
                walk_banks(child)
        elif isinstance(node,list):
            for child in node:
                walk_banks(child)

    for raw in raws:
        try: payload = json.loads(raw.payload_json or "{}")
        except Exception: continue
        if raw.module == "boleto_options":
            wallet_names.update(_wallets_from_boleto_options(payload))
            continue
        walk_banks(payload)
        # O external_id do detalhe é o ID solicitado; ajuda quando a resposta
        # individual não repete explicitamente o identificador no corpo.
        if raw.module == "bank_detail":
            bid=str(raw.external_id or "").strip()
            name=text(deep_find(payload,("SA6_Desc","nome_banco","banco_desc","nome","descricao","banco"))).strip()
            if bid and name and not name.lower().startswith("banco "):
                bank_names[bid]=name
            if bid:
                wallet_names.update(_wallets_from_bank_payload(payload,bid))
        else:
            # Na listagem, associa carteira somente ao banco presente no próprio
            # registro para não cruzar carteiras de bancos diferentes.
            bid=text(deep_find(payload,("SA6_ID","id_banco","banco_id","idBanco"))).strip()
            if bid:
                wallet_names.update(_wallets_from_bank_payload(payload,bid))
    return bank_names, wallet_names


def _bank_map(db, cid: int):
    return _finance_maps(db, cid)[0]

def _receivable_detail_payload(db, title: FinancialTitle) -> dict:
    if title.kind != "RECEBER" or not title.erpflex_id:
        return {}
    raw = db.scalar(select(RawRecord).where(
        RawRecord.company_id == title.company_id, RawRecord.source == "ERPFLEX",
        RawRecord.module == "receber_detalhe", RawRecord.external_id == str(title.erpflex_id)
    ).order_by(RawRecord.id.desc()).limit(1))
    if not raw:
        return {}
    try:
        return json.loads(raw.payload_json or "{}")
    except Exception:
        return {}


def _generic_financial_label(value: str | None, prefixes: tuple[str, ...]) -> bool:
    v = text(value).strip().lower()
    if not v:
        return True
    return any(v.startswith(x.lower()) for x in prefixes)


def _collection_channel(bank: str, bank_id: str, wallet: str, wallet_id: str, contract_rule=None) -> dict:
    """Classifica a forma de cobrança sem tratar ausência de banco como erro.

    Regras:
    - contrato configurado: CONTRATO;
    - banco identificado: cobrança bancária;
    - sem banco, mas com carteira identificada: cobrança por carteira;
    - sem banco e sem carteira: cobrança não identificada.
    """
    b = text(bank).strip()
    w = text(wallet).strip()
    bid = text(bank_id).strip()
    wid = text(wallet_id).strip()
    bank_missing = (bid in {"", "0"}) and _generic_financial_label(b, ("Sem banco", "Banco ", "Banco ID ", "Cobrança por carteira", "Cobranca por carteira"))
    wallet_missing = (wid in {"", "0"}) and _generic_financial_label(w, ("Sem carteira", "Carteira ", "Carteira não", "Carteira nao"))
    if contract_rule:
        return {"type": "CONTRATO", "label": "Cobrança por contrato", "bank": "Sem banco", "wallet": "CONTRATO"}
    if not bank_missing:
        return {"type": "BANCO", "label": "Cobrança bancária", "bank": b or (f"Banco {bid}" if bid else "Banco"), "wallet": w or "Sem carteira"}
    if not wallet_missing:
        return {"type": "CARTEIRA", "label": "Cobrança por carteira", "bank": "Cobrança por carteira", "wallet": w or (f"Carteira {wid}" if wid else "Carteira")}
    return {"type": "NAO_IDENTIFICADA", "label": "Cobrança não identificada", "bank": "Sem banco", "wallet": "Sem carteira"}


def _financial_display(db, title: FinancialTitle, partner: Partner | None, bank_names: dict[str, str] | None = None,
                       wallet_names: dict[tuple[str,str],str] | None = None):
    if bank_names is None or wallet_names is None:
        bank_names, wallet_names = _finance_maps(db, title.company_id)
    payload = _load_raw_payload(db, title.raw_record_id)
    detail = _receivable_detail_payload(db, title)
    partner_name = (partner.name if partner and partner.name and partner.name != "Não identificado" else "")
    if not partner_name:
        fields = ("cliente_desc", "cliente_nome", "cliente", "razao_social", "nome_cliente") if title.kind == "RECEBER" else ("fornecedor_desc", "fornecedor_nome", "fornecedor", "razao_social", "nome_fornecedor")
        partner_name = text(deep_find(detail, fields)) or text(deep_find(payload, fields)) or "—"
    issue = title.issue_date or normalize_date(deep_find(detail, ("emissao", "data_emissao", "data_inclusao", "dt_inclusao", "data"))) or normalize_date(deep_find(payload, ("emissao", "data_emissao", "data_inclusao", "dt_inclusao", "data"))) or "—"

    detail_ref = financial_bank_wallet_fields(detail)
    payload_ref = financial_bank_wallet_fields(payload)
    bank_id = detail_ref["bank_id"] or payload_ref["bank_id"]
    if not bank_id and text(title.bank).lower().startswith("banco "):
        bank_id = text(title.bank).split(" ", 1)[1].strip()
    elif not bank_id and text(title.bank).isdigit():
        bank_id = text(title.bank)
    bank_desc = detail_ref["bank_desc"] or payload_ref["bank_desc"]
    stored_bank = "" if (_generic_financial_label(title.bank, ("Sem banco", "Banco ", "Banco ID ")) or text(title.bank).isdigit()) else text(title.bank)
    bank = bank_desc or bank_names.get(bank_id, "") or stored_bank
    if not bank:
        bank = "Sem banco informado pela API" if bank_id in {"", "0"} else f"Banco {bank_id}"

    wallet_id = detail_ref["wallet_id"] or payload_ref["wallet_id"]
    if not wallet_id and text(title.wallet).lower().startswith("carteira "):
        possible = text(title.wallet).split(" ", 1)[1].strip()
        wallet_id = possible if possible.isdigit() else ""
    elif not wallet_id and text(title.wallet).isdigit():
        wallet_id = text(title.wallet)
    wallet_desc = detail_ref["wallet_desc"] or payload_ref["wallet_desc"]
    stored_wallet = "" if (_generic_financial_label(title.wallet, ("Sem carteira", "Carteira ", "Carteira não ")) or text(title.wallet).isdigit()) else text(title.wallet)
    wallet = wallet_desc or wallet_names.get((bank_id, wallet_id), "") or wallet_names.get(("", wallet_id), "") or stored_wallet
    if not wallet:
        wallet = "Carteira não informada pela API" if wallet_id in {"", "0"} else f"Carteira {wallet_id}"
    merged_fin = {**(payload or {}), **(detail or {})}
    nf_number = _title_nf_number(merged_fin)
    faturamento_id = _title_faturamento_id(merged_fin)
    title_number = _title_number(merged_fin, title.erpflex_id)
    order_number = _title_order_number(merged_fin, title.document or "")
    contract_rule = None
    if title.kind == "RECEBER" and title.partner_id:
        contract_rule = db.scalar(select(CollectionCustomerRule).where(
            CollectionCustomerRule.company_id == title.company_id,
            CollectionCustomerRule.partner_id == title.partner_id,
            CollectionCustomerRule.has_collection_contract == True
        ).limit(1))
    discount_percent = 0.0
    if contract_rule and str(contract_rule.contract_discount_application or "FINANCEIRO").upper() == "FINANCEIRO":
        discount_percent = max(0.0, min(float(contract_rule.contract_discount_percent or 0), 100.0))
    gross_value = max(0.0, float(title.value or 0))
    contract_discount_value = gross_value * discount_percent / 100.0
    net_value = max(0.0, gross_value - contract_discount_value)
    channel = _collection_channel(bank, bank_id, wallet, wallet_id, contract_rule)
    bank = channel["bank"]
    wallet = channel["wallet"]
    if contract_rule:
        bank_id = ""
        wallet_id = ""
    return {"partner": partner_name, "issue_date": issue, "bank": bank, "bank_id": bank_id, "wallet": wallet, "wallet_id": wallet_id,
            "collection_type": channel["type"], "collection_label": channel["label"],
            "nf_number": nf_number, "faturamento_id": faturamento_id, "title_number": title_number, "order_number": order_number,
            "contract_discount_percent": discount_percent, "contract_discount_value": contract_discount_value, "net_value": net_value,
            "payload": payload, "detail_payload": detail}


def _save_receivable_detail(db, title: FinancialTitle, detail: dict, bank_names: dict[str, str] | None = None,
                            wallet_names: dict[tuple[str,str],str] | None = None) -> None:
    if not detail:
        return
    ext = str(title.erpflex_id)
    _save_raw_detail(db, title.company_id, "receber_detalhe", ext, detail)
    if bank_names is None or wallet_names is None:
        bank_names, wallet_names = _finance_maps(db, title.company_id)
    fin_ref = financial_bank_wallet_fields(detail)
    bank_id = fin_ref["bank_id"]
    bank_desc = fin_ref["bank_desc"]
    wallet_id = fin_ref["wallet_id"]
    wallet_desc = fin_ref["wallet_desc"]
    if bank_desc:
        title.bank = bank_desc
    elif bank_id:
        title.bank = bank_names.get(bank_id) or VERIFIED_BANK_NAMES.get(bank_id) or f"Banco {bank_id}"
    if wallet_desc:
        title.wallet = wallet_desc
    elif wallet_id:
        title.wallet = wallet_names.get((bank_id, wallet_id)) or wallet_names.get(("", wallet_id)) or f"Carteira {wallet_id}"
    issue = normalize_date(deep_find(detail, ("emissao", "data_emissao", "data_inclusao", "dt_inclusao", "data_lancamento", "dt_lancamento", "data")))
    if issue and not title.issue_date:
        title.issue_date = issue
    due = normalize_date(deep_find(detail, ("vencimento", "data_vencimento", "dt_vencimento", "dataVencimento", "dtVencimento", "data_vcto", "dt_vcto")))
    if due and not title.due_date:
        title.due_date = due
    settlement = financial_settlement_info(detail, title.value)
    if settlement["date_observed"]:
        title.paid_date = settlement["paid_date"]
    elif settlement["paid_date"]:
        title.paid_date = settlement["paid_date"]
    if settlement["paid_value"] is not None:
        title.paid_value = float(settlement["paid_value"] or 0.0)

    # Recupera o cliente sem criar associação por aproximação. Primeiro usa os campos
    # explícitos do detalhe; depois NF-e/pedido relacionados, somente por identificadores exatos.
    current_partner = db.get(Partner, title.partner_id) if title.partner_id else None
    current_is_missing = (not current_partner) or text(current_partner.name).strip().lower() in {"", "não identificado", "nao identificado", "sem cadastro"}
    if current_is_missing:
        customer_id = text(deep_find(detail, ("cliente_id", "id_cliente", "codigo_cliente", "idcliente"))).strip()
        customer_name = text(deep_find(detail, ("cliente_desc", "cliente_nome", "cliente", "razao_social", "nome_cliente"))).strip()
        customer_doc = text(deep_find(detail, ("cliente_cnpj", "cnpj_cliente", "cpf_cnpj", "cnpj_cpf", "cnpjcpf", "documento_cliente"))).strip()
        if customer_id or customer_name or customer_doc:
            partner = _partner(db, title.company_id, "customer", detail, erpflex_id_hint=customer_id or None)
            if partner and text(partner.name).strip().lower() not in {"", "não identificado", "nao identificado"}:
                title.partner_id = partner.id

    if not title.partner_id or (db.get(Partner, title.partner_id) and text(db.get(Partner, title.partner_id).name).strip().lower() in {"não identificado", "nao identificado"}):
        nf_number = _title_nf_number(detail)
        faturamento_id = _title_faturamento_id(detail)
        inv = None
        if faturamento_id:
            inv = db.scalar(select(SalesInvoice).where(SalesInvoice.company_id == title.company_id, SalesInvoice.erpflex_id == faturamento_id).limit(1))
        if not inv and nf_number:
            inv = db.scalar(select(SalesInvoice).where(SalesInvoice.company_id == title.company_id, SalesInvoice.number == nf_number).limit(1))
        if inv and inv.customer_id:
            title.partner_id = inv.customer_id
        else:
            order_id = text(deep_find(detail, ("orcamento_id", "id_orcamento", "pedido_id", "id_pedido", "solicitacao_id", "id_solicitacao"))).strip()
            order_number = _title_order_number(detail, "")
            order = None
            if order_id:
                order = db.scalar(select(SalesOrder).where(SalesOrder.company_id == title.company_id, SalesOrder.erpflex_id == order_id).limit(1))
            if not order and order_number:
                order = db.scalar(select(SalesOrder).where(SalesOrder.company_id == title.company_id, SalesOrder.number == order_number).limit(1))
            if order and order.customer_id:
                title.partner_id = order.customer_id


def _ensure_bank_detail(db, client: ERPFlexClient, cid: int, bank_id: str) -> bool:
    bid = text(bank_id)
    if not bid or bid == "0":
        return False
    existing = db.scalar(select(RawRecord).where(
        RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "bank_detail",
        RawRecord.external_id == bid
    ).limit(1))
    if existing:
        return True
    try:
        detail = client.bank_detail(bid)
    except Exception:
        return False
    if not detail:
        return False
    _save_raw_detail(db, cid, "bank_detail", bid, detail)
    return True

def _sales_note_context(db, cid: int, invoice_id: int):
    row = db.execute(select(SalesInvoice, Partner).outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                     .where(SalesInvoice.company_id == cid, SalesInvoice.id == invoice_id)).first()
    if not row:
        return None
    inv, customer = row
    payload = _load_raw_payload(db, inv.raw_record_id)
    detail_payload = _sales_invoice_detail_payload(db, cid, inv)
    if detail_payload:
        merged_payload = dict(payload or {})
        merged_payload.update(detail_payload)
        payload = merged_payload
    def val(*names, default=""):
        v = deep_find(payload, tuple(names)) if payload else None
        return v if v not in (None, "") else default
    header = {
        "number": inv.number or _specific_nf_number(payload),
        "series": inv.series or text(val("serie_da_nf", "serie", "serie_nf")),
        "model": text(val("modelo_da_nf", "modelo", "modelo_nf")),
        "key": inv.access_key or access_key_from(payload) or "",
        "issue_date": inv.issue_date or text(val("data_emissao", "emissao", "dt_emissao")),
        "nature": text(val("natureza_da_operacao", "natureza_operacao", "natureza")),
        "cfop": text(val("cfop", "cod_cfop")),
        "status": _invoice_status(payload).get("raw") or text(val("status_danfe", "status", "situacao")),
        "customer_name": (customer.name if customer else "") or text(val("cliente", "razao_social", "destinatario")),
        "customer_trade": (customer.trade_name if customer else "") or text(val("nome_fantasia", "fantasia")),
        "customer_cnpj": (customer.cnpj_cpf if customer else "") or text(val("cnpj", "cpf_cnpj", "cnpj_cpf")),
        "products_total": fnum(val("valor_total_produtos", "valor_produtos", "total_produtos", "vprod")),
        "freight": fnum(val("valor_frete", "frete", "vfrete")),
        "discount": fnum(val("valor_desconto", "desconto", "vdesc")),
        "base_icms": fnum(val("base_icms", "valor_base_icms", "vbc")),
        "icms": fnum(val("valor_icms", "icms", "vicms")),
        "icms_st": fnum(val("valor_icmsst", "valor_icms_st", "icms_st", "vst")),
        "ipi": fnum(val("valor_ipi", "ipi", "vipi")),
        "pis": fnum(val("valor_pis", "pis", "vpis")),
        "cofins": fnum(val("valor_cofins", "cofins", "vcofins")),
        "total": inv.total or fnum(val("valor_nf", "valor_total_da_nota", "valor_total", "total", "valor", "vnf")),
        "carrier": inv.carrier or text(val("transportadora", "transportador", "nome_transportadora")),
        "volumes": inv.volumes or fnum(val("quantidade_volume", "qtd_volume", "volumes", "qvol")),
        "delivery_address": inv.delivery_address or text(val("endereco_entrega", "logradouro_entrega", "endereco")),
        "delivery_city": inv.delivery_city or text(val("municipio_entrega", "cidade_entrega", "municipio")),
        "delivery_state": inv.delivery_state or text(val("uf_entrega", "uf")),
        "customer_address": (customer.address if customer else "") or text(val("destinatario_endereco", "endereco_destinatario", "endereco_entrega")),
        "customer_district": (customer.district if customer else "") or text(val("destinatario_bairro", "bairro_destinatario", "bairro_entrega")),
        "customer_city": (customer.city if customer else "") or text(val("destinatario_municipio", "municipio_destinatario", "municipio_entrega")),
        "customer_state": (customer.state if customer else "") or text(val("destinatario_uf", "uf_destinatario", "uf_entrega")),
        "customer_zip": (customer.zip_code if customer else "") or text(val("destinatario_cep", "cep_destinatario", "cep_entrega")),
        "customer_ie": text(val("ie_destinatario", "inscricao_estadual_destinatario")),
        "customer_phone": text(val("telefone_destinatario", "fone_destinatario")),
        "issuer_ie": text(val("ie_emitente", "inscricao_estadual_emitente")),
        "issuer_address": text(val("endereco_emitente", "logradouro_emitente")),
        "issuer_district": text(val("bairro_emitente")),
        "issuer_city": text(val("municipio_emitente", "cidade_emitente")),
        "issuer_state": text(val("uf_emitente")),
        "issuer_zip": text(val("cep_emitente")),
        "issuer_phone": text(val("telefone_emitente", "fone_emitente")),
        "protocol": text(val("protocolo_autorizacao", "protocolo", "numero_protocolo")),
        "authorization_date": text(val("data_autorizacao", "dh_recibo", "data_protocolo")),
        "entry_exit_date": text(val("data_saida", "data_entrada_saida", "saida")),
        "entry_exit_time": text(val("hora_saida", "hora_entrada_saida")),
        "freight_mode": text(val("modalidade_frete", "mod_frete")),
        "gross_weight": fnum(val("peso_bruto", "pesoBruto")),
        "net_weight": fnum(val("peso_liquido", "pesoLiquido")),
        "volume_brand": text(val("marca_volume", "marca")),
        "volume_number": text(val("numero_volume", "numeracao_volume")),
        "additional_info": text(val("informacoes_complementares", "informacoes_adicionais", "observacao", "observacoes")),
    }
    items, items_source = _sales_items_with_fallback(db, cid, inv, payload)
    header["items_source"] = items_source
    return inv, customer, items, payload, header


@app.get("/faturamento", response_class=HTMLResponse)
def faturamento(request: Request, q: str = "", period: str = "all", date_from: str = "", date_to: str = "",
                nf_status: str = "all", page: int = 1, per_page: int = 0, cols: str = "", save_view: int = 0,
                items_updated: int = 0, items_failed: int = 0):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        # Repara automaticamente registros de versões antigas onde `documento`/pedido foi usado como NF.
        if _repair_sales_invoice_core(db, cid):
            db.commit()
        column_defs, selected_cols, pp = _module_view_settings(db, request, cid, "faturamento", cols, per_page, save_view)
        period, start, end = _period_bounds(period, date_from, date_to)
        valid_nf = and_(
            SalesInvoice.number.is_not(None), SalesInvoice.number != "",
            func.ltrim(func.trim(SalesInvoice.number), "0") != ""
        )
        excluded_cfops = active_excluded_cfops(db, cid)
        cfop_excluded_ids = excluded_invoice_ids(db, cid, excluded_cfops)
        base_where = (SalesInvoice.company_id == cid, valid_nf)
        stmt = select(SalesInvoice, Partner).outerjoin(Partner, SalesInvoice.customer_id == Partner.id).outerjoin(RawRecord, SalesInvoice.raw_record_id == RawRecord.id).where(*base_where)
        count_stmt = select(func.count(SalesInvoice.id)).outerjoin(Partner, SalesInvoice.customer_id == Partner.id).outerjoin(RawRecord, SalesInvoice.raw_record_id == RawRecord.id).where(*base_where)
        if cfop_excluded_ids:
            stmt = stmt.where(SalesInvoice.id.not_in(cfop_excluded_ids))
            count_stmt = count_stmt.where(SalesInvoice.id.not_in(cfop_excluded_ids))
        if q.strip():
            like = f"%{q.strip()}%"
            cond = or_(SalesInvoice.number.ilike(like), SalesInvoice.access_key.ilike(like), Partner.name.ilike(like), RawRecord.payload_json.ilike(like))
            stmt = stmt.where(cond); count_stmt = count_stmt.where(cond)
        stmt = _apply_date_range(stmt, SalesInvoice.issue_date, start, end)
        count_stmt = _apply_date_range(count_stmt, SalesInvoice.issue_date, start, end)
        nf_status = nf_status if nf_status in {"all", "active", "cancelled"} else "all"
        ordered_stmt = stmt.order_by(SalesInvoice.issue_date.desc(), SalesInvoice.id.desc())
        if nf_status == "all":
            total_rows = db.scalar(count_stmt) or 0
            pages = max(1, (total_rows + pp - 1)//pp); page = min(max(1, page), pages)
            rows = db.execute(ordered_stmt.offset((page-1)*pp).limit(pp)).all()
        else:
            # Status fiscal é interpretado somente pelos campos reais presentes no payload.
            # Filtramos após leitura para não inventar uma regra SQL baseada em texto parcial.
            status_rows = db.execute(ordered_stmt).all()
            want_cancelled = nf_status == "cancelled"
            status_rows = [r for r in status_rows if _invoice_status(_load_raw_payload(db, r[0].raw_record_id)).get("cancelled") == want_cancelled]
            total_rows = len(status_rows)
            pages = max(1, (total_rows + pp - 1)//pp); page = min(max(1, page), pages)
            rows = status_rows[(page-1)*pp:page*pp]
        invoices = [inv for inv, _p in rows]
        payments = _invoice_payment_map(db, cid, invoices)
        item_info = {}; invoice_display = {}
        for inv, _partner_row in rows:
            payload = _load_raw_payload(db, inv.raw_record_id)
            items, source = _sales_items_with_fallback(db, cid, inv, payload)
            info = _product_summary(items); info["source"] = source; item_info[inv.id] = info
            invoice_display[inv.id] = {
                "order_number": _invoice_order_number(payload),
                "status": _invoice_status(payload),
                "payment": payments.get(inv.id, {}).get("summary", {}),
            }
        params = {"q": q, "period": period, "date_from": date_from, "date_to": date_to, "nf_status": nf_status, "per_page": pp, "cols": ",".join(selected_cols)}
        prev_url, next_url = _page_urls("/faturamento", page, pages, params)
    return render(request, "faturamento.html", company=company, rows=rows, q=q, period=period,
                  date_from=date_from, date_to=date_to, period_label=_period_label(period,start,end),
                  column_defs=column_defs, selected_cols=selected_cols, per_page=pp, page=page, pages=pages,
                  total_rows=total_rows, prev_url=prev_url, next_url=next_url, item_info=item_info, nf_status=nf_status,
                  invoice_display=invoice_display, payments=payments, items_updated=items_updated, items_failed=items_failed,
                  excluded_cfops=sorted(excluded_cfops), excluded_invoice_count=len(cfop_excluded_ids))


@app.get("/faturamento/cfops-excluidos", response_class=HTMLResponse)
def faturamento_cfops_excluidos(request: Request, saved: str = "", error: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rules = db.scalars(select(SalesCfopExclusion).where(
            SalesCfopExclusion.company_id == cid
        ).order_by(SalesCfopExclusion.cfop)).all()
        active = active_excluded_cfops(db, cid)
        affected_ids = excluded_invoice_ids(db, cid, active)
        affected_rows = []
        if affected_ids:
            affected_rows = db.execute(
                select(SalesInvoice, Partner)
                .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                .where(SalesInvoice.company_id == cid, SalesInvoice.id.in_(affected_ids))
                .order_by(SalesInvoice.issue_date.desc(), SalesInvoice.id.desc())
                .limit(100)
            ).all()
        affected_total = round(float(db.scalar(select(func.sum(SalesInvoice.total)).where(SalesInvoice.id.in_(affected_ids))) or 0), 2) if affected_ids else 0.0
        cfops_by_invoice = invoice_cfops(db, {inv.id for inv, _p in affected_rows})
    return render(request, "faturamento_cfops.html", company=company, rules=rules, active_cfops=sorted(active),
                  affected_rows=affected_rows, affected_total=affected_total, affected_count=len(affected_ids),
                  cfops_by_invoice=cfops_by_invoice, saved=saved, error=error)


@app.post("/faturamento/cfops-excluidos")
async def faturamento_cfops_excluidos_salvar(request: Request):
    form = await request.form()
    raw = str(form.get("cfops") or "")
    description = str(form.get("description") or "").strip()[:255] or None
    candidates = [normalize_cfop(x) for x in re.split(r"[\s,;|/]+", raw)]
    cfops = sorted({x for x in candidates if x})
    if not cfops:
        return RedirectResponse("/faturamento/cfops-excluidos?error=cfop-invalido", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        for cfop in cfops:
            row = db.scalar(select(SalesCfopExclusion).where(
                SalesCfopExclusion.company_id == cid, SalesCfopExclusion.cfop == cfop
            ).limit(1))
            if not row:
                row = SalesCfopExclusion(company_id=cid, cfop=cfop, description=description, active=True)
                db.add(row)
            else:
                row.active = True
                if description:
                    row.description = description
        db.flush()
        add_audit(db, ac, "CFOP_EXCLUSAO_VENDA_ATUALIZADA", "sales_cfop_exclusion", None, ", ".join(cfops))
        db.commit()
    return RedirectResponse("/faturamento/cfops-excluidos?saved=1", status_code=303)


@app.post("/faturamento/cfops-excluidos/{rule_id}/toggle")
def faturamento_cfop_toggle(request: Request, rule_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(SalesCfopExclusion).where(
            SalesCfopExclusion.id == rule_id, SalesCfopExclusion.company_id == cid
        ).limit(1))
        if row:
            row.active = not bool(row.active)
            db.flush()
            add_audit(db, ac, "CFOP_EXCLUSAO_VENDA_TOGGLE", "sales_cfop_exclusion", row.id, f"CFOP {row.cfop} · ativo={row.active}")
            db.commit()
    return RedirectResponse("/faturamento/cfops-excluidos", status_code=303)


@app.post("/faturamento/cfops-excluidos/{rule_id}/excluir")
def faturamento_cfop_excluir(request: Request, rule_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(SalesCfopExclusion).where(
            SalesCfopExclusion.id == rule_id, SalesCfopExclusion.company_id == cid
        ).limit(1))
        if row:
            detail = f"CFOP {row.cfop}"
            db.delete(row)
            add_audit(db, ac, "CFOP_EXCLUSAO_VENDA_REMOVIDA", "sales_cfop_exclusion", rule_id, detail)
            db.commit()
    return RedirectResponse("/faturamento/cfops-excluidos", status_code=303)


@app.post("/faturamento/atualizar-itens")
def faturamento_atualizar_itens(request: Request, invoice_id: list[int] = Form(default=[]), q: str = Form(""),
                                period: str = Form("all"), date_from: str = Form(""), date_to: str = Form(""), nf_status: str = Form("all"),
                                per_page: int = Form(25), page: int = Form(1), cols: str = Form("")):
    # V1.3.23: rota à prova de erro. Itens são obtidos pelo pedido relacionado
    # usando o endpoint oficial /api/venda/solicitacao/{id}.
    updated = failed = 0
    try:
        with SessionLocal() as db:
            cid, _company = company_context(db, request)
            ids = [int(x) for x in (invoice_id or []) if str(x).isdigit()]
            invoices = db.scalars(select(SalesInvoice).where(
                SalesInvoice.company_id == cid, SalesInvoice.id.in_(ids or [-1])
            )).all()
            settings = get_erpflex_settings(db, cid)
            client = ERPFlexClient(settings)
            try:
                for inv in invoices:
                    try:
                        count, _source = _hydrate_sales_invoice_items(db, cid, inv, client)
                        if count:
                            updated += 1
                        else:
                            failed += 1
                    except Exception:
                        failed += 1
                db.commit()
            finally:
                client.close()
    except Exception:
        # Nunca deixar uma ação de enriquecimento derrubar a página inteira.
        failed = max(failed, len(invoice_id or []) or 1)
    params={"q":q,"period":period,"date_from":date_from,"date_to":date_to,"per_page":per_page,"page":page,"cols":cols,"items_updated":updated,"items_failed":failed}
    return RedirectResponse("/faturamento?"+urlencode(params), status_code=303)


@app.post("/faturamento/{invoice_id}/atualizar-itens")
def faturamento_atualizar_item_unico(request: Request, invoice_id: int):
    ok = 0
    try:
        with SessionLocal() as db:
            cid, _company = company_context(db, request)
            inv = db.scalar(select(SalesInvoice).where(SalesInvoice.company_id == cid, SalesInvoice.id == invoice_id).limit(1))
            if inv:
                settings = get_erpflex_settings(db, cid)
                client = ERPFlexClient(settings)
                try:
                    count, _source = _hydrate_sales_invoice_items(db, cid, inv, client)
                    ok = 1 if count else 0
                    db.commit()
                finally:
                    client.close()
    except Exception:
        ok = 0
    return RedirectResponse(f"/faturamento/{invoice_id}?items_updated={ok}", status_code=303)


@app.get("/faturamento/{invoice_id}", response_class=HTMLResponse)
def faturamento_detalhe(request: Request, invoice_id: int, items_updated: int = 0):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        ctx = _sales_note_context(db, cid, invoice_id)
        if not ctx:
            return HTMLResponse("NF-e não encontrada.", status_code=404)
        inv, customer, items, payload, header = ctx
        payment_block = _invoice_payment_map(db, cid, [inv]).get(inv.id, {"titles":[],"summary":{}})
        status_info = _invoice_status(payload)
        order_number = _invoice_order_number(payload)
    return render(request, "faturamento_nota.html", company=company, inv=inv, customer=customer, items=items,
                  payload=payload, header=header, print_mode=False, items_updated=items_updated,
                  payment_block=payment_block, status_info=status_info, order_number=order_number)


@app.get("/faturamento/{invoice_id}/imprimir", response_class=HTMLResponse)
def faturamento_imprimir(request: Request, invoice_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        ctx = _sales_note_context(db, cid, invoice_id)
        if not ctx:
            return HTMLResponse("NF-e não encontrada.", status_code=404)
        inv, customer, items, payload, header = ctx
    return render(request, "danfe_impressao.html", company=company, inv=inv, customer=customer, items=items,
                  payload=payload, header=header, document_kind="saida")


@app.get("/faturamento/regras-comerciais", response_class=HTMLResponse)
def faturamento_regras_comerciais(request: Request, saved: str = "", q: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        customer_stmt = select(Partner).where(Partner.company_id == cid, Partner.role_customer == True)
        if q.strip():
            term = f"%{q.strip()}%"
            customer_stmt = customer_stmt.where(or_(Partner.name.ilike(term), Partner.trade_name.ilike(term), Partner.cnpj_cpf.ilike(term)))
        customers = db.scalars(customer_stmt.order_by(Partner.name).limit(500)).all()
        contract_rows = db.execute(
            select(CollectionCustomerRule, Partner)
            .join(Partner, Partner.id == CollectionCustomerRule.partner_id)
            .where(CollectionCustomerRule.company_id == cid, CollectionCustomerRule.has_collection_contract == True)
            .order_by(Partner.name)
        ).all()
        rule_rows = db.execute(
            select(CommercialPriceRule, Partner)
            .join(Partner, Partner.id == CommercialPriceRule.partner_id)
            .where(CommercialPriceRule.company_id == cid)
            .order_by(CommercialPriceRule.active.desc(), Partner.name, CommercialPriceRule.id.desc())
        ).all()
    return render(request, "faturamento_regras_comerciais.html", company=company, customers=customers, contract_rows=contract_rows, rule_rows=rule_rows, saved=saved, q=q)


@app.post("/faturamento/regras-comerciais")
async def faturamento_regras_comerciais_salvar(request: Request):
    form = await request.form()
    try:
        partner_id = int(form.get("partner_id") or 0)
    except Exception:
        partner_id = 0
    scope_type = str(form.get("scope_type") or "GENERAL").upper()
    rule_type = str(form.get("rule_type") or "DISCOUNT_PERCENT").upper()
    scope_value = str(form.get("scope_value") or "").strip() or None
    valid_from = str(form.get("valid_from") or "").strip() or None
    valid_to = str(form.get("valid_to") or "").strip() or None
    notes = str(form.get("notes") or "").strip() or None
    active = str(form.get("active") or "1") == "1"
    try:
        rule_value = float(str(form.get("rule_value") or "0").replace(",", "."))
    except Exception:
        rule_value = 0.0
    if scope_type not in {"GENERAL", "PRODUCT", "CATEGORY", "SUBCATEGORY"}:
        scope_type = "GENERAL"
    if rule_type not in {"DISCOUNT_PERCENT", "SURCHARGE_PERCENT", "FIXED_PRICE"}:
        rule_type = "DISCOUNT_PERCENT"
    if rule_type in {"DISCOUNT_PERCENT", "SURCHARGE_PERCENT"}:
        rule_value = max(0.0, min(rule_value, 100.0))
    else:
        rule_value = max(0.0, rule_value)
    if scope_type != "GENERAL" and not scope_value:
        return RedirectResponse("/faturamento/regras-comerciais?saved=escopo-obrigatorio", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        partner = db.scalar(select(Partner).where(Partner.id == partner_id, Partner.company_id == cid, Partner.role_customer == True).limit(1))
        if not partner:
            return RedirectResponse("/faturamento/regras-comerciais?saved=cliente-invalido", status_code=303)
        row = CommercialPriceRule(company_id=cid, partner_id=partner_id, scope_type=scope_type, scope_value=scope_value, rule_type=rule_type, rule_value=rule_value, valid_from=valid_from, valid_to=valid_to, active=active, notes=notes)
        db.add(row); db.flush()
        ac = access_context(db, request)
        add_audit(db, ac, "REGRA_COMERCIAL_CRIADA", "commercial_price_rule", row.id, f"cliente={partner.name}; escopo={scope_type}:{scope_value or '*'}; regra={rule_type}:{rule_value}")
        db.commit()
    return RedirectResponse("/faturamento/regras-comerciais?saved=1", status_code=303)


@app.post("/faturamento/regras-comerciais/{rule_id}/toggle")
def faturamento_regra_comercial_toggle(request: Request, rule_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.scalar(select(CommercialPriceRule).where(CommercialPriceRule.id == rule_id, CommercialPriceRule.company_id == cid).limit(1))
        if row:
            row.active = not bool(row.active)
            ac = access_context(db, request)
            add_audit(db, ac, "REGRA_COMERCIAL_TOGGLE", "commercial_price_rule", row.id, f"ativo={row.active}")
            db.commit()
    return RedirectResponse("/faturamento/regras-comerciais", status_code=303)


@app.post("/faturamento/regras-comerciais/{rule_id}/excluir")
def faturamento_regra_comercial_excluir(request: Request, rule_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.scalar(select(CommercialPriceRule).where(CommercialPriceRule.id == rule_id, CommercialPriceRule.company_id == cid).limit(1))
        if row:
            ac = access_context(db, request)
            add_audit(db, ac, "REGRA_COMERCIAL_REMOVIDA", "commercial_price_rule", row.id, f"escopo={row.scope_type}:{row.scope_value or '*'}")
            db.delete(row); db.commit()
    return RedirectResponse("/faturamento/regras-comerciais", status_code=303)


@app.post("/faturamento/regras-comerciais/contrato/{partner_id}")
async def faturamento_regra_contrato_aplicacao(request: Request, partner_id: int):
    form = await request.form()
    application = str(form.get("application") or "FINANCEIRO").upper()
    if application not in {"FINANCEIRO", "PRECO"}:
        application = "FINANCEIRO"
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.scalar(select(CollectionCustomerRule).where(CollectionCustomerRule.company_id == cid, CollectionCustomerRule.partner_id == partner_id, CollectionCustomerRule.has_collection_contract == True).limit(1))
        if row:
            row.contract_discount_application = application
            ac = access_context(db, request)
            add_audit(db, ac, "CONTRATO_DESCONTO_APLICACAO", "collection_customer_rule", row.id, f"aplicacao={application}")
            db.commit()
    return RedirectResponse("/faturamento/regras-comerciais?saved=contrato", status_code=303)


@app.get("/compras", response_class=HTMLResponse)
def compras(request: Request, status: str = "", q: str = "", period: str = "all", date_from: str = "", date_to: str = "", nf_filter: str = "valid",
            page: int = 1, per_page: int = 0, cols: str = "", save_view: int = 0, items_updated: int = 0, items_failed: int = 0):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        column_defs, selected_cols, pp = _module_view_settings(db, request, cid, "compras", cols, per_page, save_view)
        period, start, end = _period_bounds(period, date_from, date_to)
        stmt = select(PurchaseInvoice, Partner).outerjoin(Partner, PurchaseInvoice.supplier_id == Partner.id).outerjoin(RawRecord, PurchaseInvoice.erpflex_raw_id == RawRecord.id).where(PurchaseInvoice.company_id == cid)
        count_stmt = select(func.count(PurchaseInvoice.id)).outerjoin(Partner, PurchaseInvoice.supplier_id == Partner.id).outerjoin(RawRecord, PurchaseInvoice.erpflex_raw_id == RawRecord.id).where(PurchaseInvoice.company_id == cid)
        nf_filter = nf_filter if nf_filter in {"valid", "all", "zero"} else "valid"
        zero_nf = or_(PurchaseInvoice.number.is_(None), func.ltrim(func.trim(PurchaseInvoice.number), "0") == "")
        if nf_filter == "valid":
            stmt = stmt.where(~zero_nf); count_stmt = count_stmt.where(~zero_nf)
        elif nf_filter == "zero":
            stmt = stmt.where(zero_nf); count_stmt = count_stmt.where(zero_nf)
        if status:
            stmt = stmt.where(PurchaseInvoice.reconciliation_status == status); count_stmt = count_stmt.where(PurchaseInvoice.reconciliation_status == status)
        if q.strip():
            like = f"%{q.strip()}%"
            cond = or_(PurchaseInvoice.number.ilike(like), PurchaseInvoice.access_key.ilike(like), Partner.name.ilike(like), RawRecord.payload_json.ilike(like))
            stmt = stmt.where(cond); count_stmt = count_stmt.where(cond)
        stmt = _apply_date_range(stmt, PurchaseInvoice.issue_date, start, end)
        count_stmt = _apply_date_range(count_stmt, PurchaseInvoice.issue_date, start, end)
        total_rows = db.scalar(count_stmt) or 0
        pages = max(1, (total_rows + pp - 1)//pp); page = min(max(1,page), pages)
        rows = db.execute(stmt.order_by(PurchaseInvoice.issue_date.desc(), PurchaseInvoice.id.desc()).offset((page-1)*pp).limit(pp)).all()
        ids = [inv.id for inv,_ in rows]
        item_info = {}
        for inv, _supplier_row in rows:
            _items, info = _purchase_items_display(db, inv)
            item_info[inv.id] = info
        payments = _purchase_payment_map(db, cid, [inv for inv,_p in rows])
        statuses = db.execute(select(PurchaseInvoice.reconciliation_status, func.count(PurchaseInvoice.id)).where(PurchaseInvoice.company_id == cid).group_by(PurchaseInvoice.reconciliation_status)).all()
        params={"status":status,"q":q,"period":period,"date_from":date_from,"date_to":date_to,"nf_filter":nf_filter,"per_page":pp,"cols":",".join(selected_cols)}
        prev_url,next_url=_page_urls("/compras",page,pages,params)
    return render(request, "compras.html", company=company, rows=rows, statuses=statuses, status=status, q=q,
                  period=period,date_from=date_from,date_to=date_to,nf_filter=nf_filter,period_label=_period_label(period,start,end),
                  column_defs=column_defs,selected_cols=selected_cols,per_page=pp,page=page,pages=pages,total_rows=total_rows,
                  prev_url=prev_url,next_url=next_url,item_info=item_info,payments=payments,items_updated=items_updated,items_failed=items_failed)


@app.post("/compras/atualizar-itens")
def compras_atualizar_itens(request: Request, purchase_id: list[int] = Form(default=[])):
    updated = failed = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        settings = get_erpflex_settings(db, cid)
        invoices = db.scalars(select(PurchaseInvoice).where(
            PurchaseInvoice.company_id == cid, PurchaseInvoice.id.in_(purchase_id or [-1])
        )).all()
        try:
            with ERPFlexClient(settings) as client:
                for inv in invoices:
                    payload = _load_raw_payload(db, inv.erpflex_raw_id)
                    api_id = text(deep_find(payload or {}, ("id", "compra_id", "id_compra", "id_informacoes_fiscais"))) or text(inv.erpflex_id)
                    if not api_id:
                        failed += 1
                        continue
                    try:
                        detail = client.purchase_detail(api_id)
                    except Exception:
                        detail = None
                    if not detail:
                        failed += 1
                        continue
                    merged = dict(payload or {})
                    merged.update(detail)
                    if inv.erpflex_raw_id:
                        raw = db.get(RawRecord, inv.erpflex_raw_id)
                        if raw:
                            raw.payload_json = safe_json(merged)
                            raw.record_hash = payload_hash(merged)
                            raw.updated_at = datetime.utcnow()
                    count = _persist_purchase_items(db, inv, merged)
                    if count:
                        updated += 1
                    else:
                        failed += 1
                db.commit()
        except Exception:
            failed += len(invoices)
    return RedirectResponse(f"/compras?items_updated={updated}&items_failed={failed}", status_code=303)


def _purchase_note_context(db, cid: int, purchase_id: int):
    row = db.execute(
        select(PurchaseInvoice, Partner)
        .outerjoin(Partner, PurchaseInvoice.supplier_id == Partner.id)
        .where(PurchaseInvoice.company_id == cid, PurchaseInvoice.id == purchase_id)
    ).first()
    if not row:
        return None
    inv, supplier = row
    items, _item_info = _purchase_items_display(db, inv)
    payload = _load_raw_payload(db, inv.erpflex_raw_id)
    if not items and payload:
        items = _sales_items_from_payload(payload)
    def val(*names, default=""):
        v = deep_find(payload, tuple(names)) if payload else None
        return v if v not in (None, "") else default
    header = {
        "number": inv.number or _specific_nf_number(payload),
        "series": inv.series or text(val("serie_da_nf", "serie", "serie_nf")),
        "model": text(val("modelo_da_nf", "modelo", "modelo_nf")),
        "key": inv.access_key or access_key_from(payload) or "",
        "issue_date": inv.issue_date or text(val("emissao", "emissao_original", "data_emissao")),
        "entry_date": text(val("data_saida", "data_entrada", "entrada")),
        "nature": text(val("natureza_da_operacao", "natureza_operacao", "natureza")),
        "cfop": text(val("cod_cfop", "cfop")),
        "status": _invoice_status(payload).get("raw") or text(val("status_danfe", "status", "situacao")),
        "supplier_cnpj": (supplier.cnpj_cpf if supplier else "") or text(val("cnpj", "cpf_cnpj", "cnpj_cpf")),
        "supplier_name": (supplier.name if supplier else "") or text(val("cliente", "razao_social", "fornecedor")),
        "supplier_trade": (supplier.trade_name if supplier else "") or text(val("nome_fantasia", "fantasia")),
        "products_total": fnum(val("valor_total_produtos", "valor_produtos", "total_produtos")),
        "freight": fnum(val("valor_frete", "frete")),
        "discount": fnum(val("valor_desconto", "desconto")),
        "base_icms": fnum(val("base_icms", "valor_base_icms")),
        "icms": fnum(val("valor_icms", "icms")),
        "icms_st": fnum(val("valor_icmsst", "valor_icms_st", "icms_st")),
        "ipi": fnum(val("valor_ipi", "ipi")),
        "pis": fnum(val("valor_pis", "pis")),
        "cofins": fnum(val("valor_cofins", "cofins")),
        "total": inv.total_erpflex or fnum(val("valor_total_da_nota", "valor_total", "total", "valor")),
        "supplier_address": (supplier.address if supplier else "") or text(val("endereco_fornecedor", "logradouro_fornecedor", "endereco_emitente")),
        "supplier_district": (supplier.district if supplier else "") or text(val("bairro_fornecedor", "bairro_emitente")),
        "supplier_city": (supplier.city if supplier else "") or text(val("municipio_fornecedor", "cidade_fornecedor", "municipio_emitente")),
        "supplier_state": (supplier.state if supplier else "") or text(val("uf_fornecedor", "uf_emitente")),
        "supplier_zip": (supplier.zip_code if supplier else "") or text(val("cep_fornecedor", "cep_emitente")),
        "supplier_ie": text(val("ie_fornecedor", "inscricao_estadual_fornecedor", "ie_emitente")),
        "protocol": text(val("protocolo_autorizacao", "protocolo", "numero_protocolo")),
        "authorization_date": text(val("data_autorizacao", "dh_recibo", "data_protocolo")),
        "carrier": text(val("transportadora", "transportador", "nome_transportadora")),
        "volumes": fnum(val("quantidade_volume", "qtd_volume", "volumes", "qvol")),
        "freight_mode": text(val("modalidade_frete", "mod_frete")),
        "gross_weight": fnum(val("peso_bruto", "pesoBruto")),
        "net_weight": fnum(val("peso_liquido", "pesoLiquido")),
        "additional_info": text(val("informacoes_complementares", "informacoes_adicionais", "observacao", "observacoes")),
    }
    return inv, supplier, items, payload, header


@app.get("/compras/{purchase_id}", response_class=HTMLResponse)
def compra_detalhe(request: Request, purchase_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        ctx = _purchase_note_context(db, cid, purchase_id)
        if not ctx:
            return HTMLResponse("Compra não encontrada.", status_code=404)
        inv, supplier, items, payload, header = ctx
    return render(request, "compra_nota.html", company=company, inv=inv, supplier=supplier, items=items, payload=payload, header=header, print_mode=False)


@app.get("/compras/{purchase_id}/imprimir", response_class=HTMLResponse)
def compra_imprimir(request: Request, purchase_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        ctx = _purchase_note_context(db, cid, purchase_id)
        if not ctx:
            return HTMLResponse("Compra não encontrada.", status_code=404)
        inv, supplier, items, payload, header = ctx
    return render(request, "danfe_impressao.html", company=company, inv=inv, supplier=supplier, items=items,
                  payload=payload, header=header, document_kind="entrada")


def _linked_invoice_for_title(db, cid: int, title: FinancialTitle):
    """Relaciona título por ID fiscal/NF e, como último fallback, por pedido exato e único."""
    payload = _title_payload(db, title)
    nf = _title_nf_number(payload)
    faturamento_id = _title_faturamento_id(payload)
    order_number = _title_order_number(payload, title.document or "")
    if title.kind == "RECEBER":
        inv = None
        if faturamento_id:
            inv = db.scalar(select(SalesInvoice).where(
                SalesInvoice.company_id == cid, SalesInvoice.erpflex_id == faturamento_id
            ).order_by(SalesInvoice.id.desc()).limit(1))
        if not inv and nf:
            stripped = nf.lstrip("0") or "0"
            inv = db.scalar(select(SalesInvoice).where(SalesInvoice.company_id == cid, or_(
                SalesInvoice.number == nf, func.ltrim(SalesInvoice.number, "0") == stripped
            )).order_by(SalesInvoice.id.desc()).limit(1))
        if not inv and order_number:
            inv = _unique_invoice_by_order(db, cid, order_number, "RECEBER")
        return ("faturamento", inv) if inv else (None, None)
    if title.kind == "PAGAR":
        inv = None
        if nf:
            stripped = nf.lstrip("0") or "0"
            inv = db.scalar(select(PurchaseInvoice).where(PurchaseInvoice.company_id == cid, or_(
                PurchaseInvoice.number == nf, func.ltrim(PurchaseInvoice.number, "0") == stripped
            )).order_by(PurchaseInvoice.id.desc()).limit(1))
        if not inv and order_number:
            inv = _unique_invoice_by_order(db, cid, order_number, "PAGAR")
        return ("compras", inv) if inv else (None, None)
    return None, None




def _manual_collection_groups(db, cid: int, scope: str = "all", days: int = 30, q: str = "") -> list[dict]:
    """Agrupa títulos em aberto por identidade fiscal/ERP do cliente para cobrança manual."""
    today = date.today()
    horizon = today + timedelta(days=max(1, min(int(days or 30), 3650)))
    rows = db.execute(select(FinancialTitle, Partner).outerjoin(
        Partner, FinancialTitle.partner_id == Partner.id
    ).where(
        FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER",
        (FinancialTitle.value - FinancialTitle.paid_value) > 0.005,
    ).order_by(FinancialTitle.due_date, FinancialTitle.id)).all()
    bank_names, wallet_names = _finance_maps(db, cid)
    contract_map = _collection_contract_map(db, cid, [t.partner_id for t, _ in rows if t.partner_id])
    grouped: dict[str, dict] = {}
    search = (q or "").strip().lower()
    for title, partner in rows:
        due = _date_from_text(title.due_date)
        if not due:
            continue
        overdue = due < today
        upcoming = due >= today
        if scope == "overdue" and not overdue:
            continue
        if scope == "upcoming" and (not upcoming or due > horizon):
            continue
        if scope == "all" and upcoming and due > horizon:
            continue
        payload = _title_payload(db, title) or {}
        fallback = {
            "partner": (partner.trade_name or partner.name) if partner else "Sem cadastro",
            "partner_cnpj": partner.cnpj_cpf if partner else "",
            "partner_erpflex_id": partner.erpflex_id if partner else "",
            "partner_id": title.partner_id,
        }
        ident = _financial_raw_partner_identity(payload, "RECEBER", fallback)
        display = _financial_display(db, title, partner, bank_names, wallet_names)
        doc = display.get("title_number") or title.document or title.erpflex_id or "—"
        nf = display.get("nf_number") or ""
        balance = max(0.0, float(title.value or 0) - float(title.paid_value or 0))
        haystack = " ".join([ident.get("name", ""), ident.get("subtitle", ""), doc, nf]).lower()
        if search and search not in haystack:
            continue
        group = grouped.setdefault(ident["key"], {
            "key": ident["key"], "name": ident["name"], "subtitle": ident.get("subtitle", ""),
            "partner_id": title.partner_id, "titles": [], "total": 0.0, "overdue_total": 0.0,
            "upcoming_total": 0.0, "overdue_count": 0, "upcoming_count": 0,
            "contract": False, "local_email": "",
        })
        if not group["local_email"]:
            group["local_email"] = _customer_email_for_title(db, cid, title, None)
        group["contract"] = bool(group["contract"] or contract_map.get(title.partner_id, False))
        days_delta = (today - due).days if overdue else (due - today).days
        group["titles"].append({
            "id": title.id, "document": doc, "nf": nf, "issue": display.get("issue_date") or "—",
            "due": title.due_date or "—", "balance": balance, "overdue": overdue,
            "status": (f"Vencido há {days_delta} dia(s)" if overdue else ("Vence hoje" if days_delta == 0 else f"Vence em {days_delta} dia(s)")),
        })
        group["total"] += balance
        if overdue:
            group["overdue_total"] += balance; group["overdue_count"] += 1
        else:
            group["upcoming_total"] += balance; group["upcoming_count"] += 1
    result = list(grouped.values())
    for g in result:
        g["title_ids_csv"] = ",".join(str(t["id"]) for t in g["titles"])
    result.sort(key=lambda g: (0 if g["overdue_count"] else 1, -g["overdue_total"], -g["upcoming_total"], g["name"].lower()))
    return result


def _br_money(value: float) -> str:
    raw = f"{float(value or 0):,.2f}"
    return raw.replace(",", "X").replace(".", ",").replace("X", ".")


def _collection_notice_content(company: Company, group: dict, recipient: str) -> tuple[str, str, str, str]:
    """Monta assunto e corpo consolidados para um cliente, sem exigir boleto."""
    overdue = [t for t in group["titles"] if t["overdue"]]
    upcoming = [t for t in group["titles"] if not t["overdue"]]
    client = group.get("name") or "Cliente"
    if overdue and upcoming:
        subject = f"Posição de títulos em aberto - {client}"
        intro = "Segue abaixo a posição dos títulos vencidos e próximos do vencimento."
        trigger = "MANUAL_MISTO"
    elif overdue:
        subject = f"Cobrança de títulos vencidos - {client}"
        intro = "Identificamos os títulos abaixo vencidos e ainda em aberto em nosso sistema."
        trigger = "MANUAL_COBRANCA"
    else:
        subject = f"Aviso de vencimento - {client}"
        intro = "Segue aviso dos títulos abaixo com vencimento próximo."
        trigger = "MANUAL_AVISO"

    lines = ["Prezados,", "", intro, ""]
    html_rows = []
    for t in group["titles"]:
        nf = f" · NF-e {t['nf']}" if t.get("nf") else ""
        lines.append(f"- Título {t['document']}{nf} · Vencimento {t['due']} · Saldo R$ {_br_money(t['balance'])}")
        html_rows.append(
            "<tr><td style='padding:7px;border-bottom:1px solid #e6e9ef'>" + str(t["document"]) +
            "</td><td style='padding:7px;border-bottom:1px solid #e6e9ef'>" + (str(t.get("nf") or "—")) +
            "</td><td style='padding:7px;border-bottom:1px solid #e6e9ef'>" + str(t["due"]) +
            "</td><td style='padding:7px;border-bottom:1px solid #e6e9ef;text-align:right'>R$ " + _br_money(t['balance']) + "</td></tr>"
        )
    lines += ["", f"Total em aberto desta comunicação: R$ {_br_money(group['total'])}", "", "Caso o pagamento já tenha sido realizado, por favor desconsidere esta mensagem ou nos envie o comprovante.", "", "Atenciosamente,", company.trade_name or company.name]
    body = "\n".join(lines)
    html = (
        "<div style='font-family:Arial,sans-serif;color:#18304f;line-height:1.45'>"
        "<p>Prezados,</p><p>" + intro + "</p>"
        "<table style='width:100%;border-collapse:collapse;font-size:13px'><thead><tr>"
        "<th style='text-align:left;padding:7px;border-bottom:2px solid #d5dce8'>Título</th>"
        "<th style='text-align:left;padding:7px;border-bottom:2px solid #d5dce8'>NF-e</th>"
        "<th style='text-align:left;padding:7px;border-bottom:2px solid #d5dce8'>Vencimento</th>"
        "<th style='text-align:right;padding:7px;border-bottom:2px solid #d5dce8'>Saldo</th></tr></thead><tbody>" +
        "".join(html_rows) + "</tbody></table>"
        "<p><b>Total em aberto desta comunicação: R$ " + _br_money(group['total']) + "</b></p>"
        "<p>Caso o pagamento já tenha sido realizado, por favor desconsidere esta mensagem ou nos envie o comprovante.</p>"
        "<p>Atenciosamente,<br><b>" + str(company.trade_name or company.name) + "</b></p></div>"
    )
    return subject, body, html, trigger


@app.get("/financeiro/cobrancas", response_class=HTMLResponse)
def financeiro_cobrancas(request: Request, scope: str = "all", days: int = 30, q: str = "", sent: int = 0, failed: int = 0, clients: int = 0):
    scope = scope if scope in {"all", "overdue", "upcoming"} else "all"
    days = max(1, min(int(days or 30), 3650))
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        groups = _manual_collection_groups(db, cid, scope, days, q)
        smtp = get_smtp_settings(db, cid)
        totals = {
            "clients": len(groups),
            "titles": sum(len(g["titles"]) for g in groups),
            "overdue": sum(g["overdue_count"] for g in groups),
            "upcoming": sum(g["upcoming_count"] for g in groups),
            "value": sum(g["total"] for g in groups),
        }
    return render(request, "financeiro_cobrancas.html", company=company, groups=groups, scope=scope, days=days, q=q,
                  totals=totals, smtp=smtp, sent=sent, failed=failed, sent_clients=clients)


@app.post("/financeiro/cobrancas/preview", response_class=HTMLResponse)
def financeiro_cobrancas_preview(request: Request, client_keys: list[str] = Form([]), scope: str = Form("all"), days: int = Form(30), q: str = Form("")):
    if not client_keys:
        return RedirectResponse(f"/financeiro/cobrancas?scope={quote_plus(scope)}&days={int(days or 30)}&q={quote_plus(q)}", status_code=303)
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        wanted = set(client_keys)
        groups = [g for g in _manual_collection_groups(db, cid, scope, days, q) if g["key"] in wanted]
        smtp = get_smtp_settings(db, cid)
        settings = get_erpflex_settings(db, cid)
        with ERPFlexClient(settings) as client:
            for g in groups:
                first = g["titles"][0] if g["titles"] else None
                title = db.get(FinancialTitle, first["id"]) if first else None
                recipient = g.get("local_email") or ""
                if title and not recipient:
                    recipient = _customer_email_for_title(db, cid, title, client)
                g["recipient"] = recipient
                subject, body, _html, trigger = _collection_notice_content(company, g, recipient)
                g["subject"] = subject; g["body"] = body; g["trigger"] = trigger
            db.commit()
    return render(request, "financeiro_cobrancas_preview.html", company=company, groups=groups, smtp=smtp, scope=scope, days=days, q=q)


@app.post("/financeiro/cobrancas/enviar")
async def financeiro_cobrancas_enviar(request: Request):
    form = await request.form()
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        smtp = get_smtp_settings(db, cid)
        if not smtp.get("active") or not smtp.get("host") or not smtp.get("from_email"):
            return RedirectResponse("/financeiro/cobrancas?failed=1", status_code=303)
        sent = failed = sent_clients = 0
        indices = sorted({k.split("_", 1)[1] for k in form.keys() if k.startswith("ids_")})
        for idx in indices:
            ids_raw = str(form.get(f"ids_{idx}") or "")
            recipient = str(form.get(f"recipient_{idx}") or "").strip()
            title_ids = [int(x) for x in ids_raw.split(",") if x.strip().isdigit()]
            if not title_ids:
                continue
            titles = db.scalars(select(FinancialTitle).where(
                FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER", FinancialTitle.id.in_(title_ids)
            ).order_by(FinancialTitle.due_date, FinancialTitle.id)).all()
            if not titles or not recipient or "@" not in recipient:
                failed += 1
                for t in titles:
                    db.add(CollectionSendLog(company_id=cid, financial_title_id=t.id, recipient=recipient or None, trigger_type="MANUAL", status="ERRO", message="E-mail do cliente ausente ou inválido."))
                db.commit()
                continue
            # Recria um grupo somente com os títulos confirmados na prévia.
            rows = []
            for title in titles:
                partner = db.get(Partner, title.partner_id) if title.partner_id else None
                display = _financial_display(db, title, partner)
                due = _date_from_text(title.due_date)
                overdue = bool(due and due < date.today())
                rows.append({
                    "id": title.id, "document": display.get("title_number") or title.document or title.erpflex_id,
                    "nf": display.get("nf_number") or "", "due": title.due_date or "—",
                    "balance": max(0.0, float(title.value or 0)-float(title.paid_value or 0)), "overdue": overdue,
                })
            partner = db.get(Partner, titles[0].partner_id) if titles[0].partner_id else None
            payload = _title_payload(db, titles[0]) or {}
            fallback = {"partner": (partner.trade_name or partner.name) if partner else "Cliente", "partner_cnpj": partner.cnpj_cpf if partner else "", "partner_erpflex_id": partner.erpflex_id if partner else "", "partner_id": titles[0].partner_id}
            ident = _financial_raw_partner_identity(payload, "RECEBER", fallback)
            group = {"name": ident["name"], "titles": rows, "total": sum(r["balance"] for r in rows)}
            subject, body, html, trigger = _collection_notice_content(company, group, recipient)
            try:
                _smtp_send_notice(smtp, recipient, subject, body, html)
                ac = access_context(db, request)
                add_audit(db, ac, "COBRANCA_EMAIL_MANUAL", "partner", titles[0].partner_id, f"{len(titles)} título(s); destinatário {recipient}; tipo {trigger}")
                for t in titles:
                    db.add(CollectionSendLog(company_id=cid, financial_title_id=t.id, recipient=recipient, trigger_type=trigger, status="ENVIADO", message=subject))
                db.commit(); sent += len(titles); sent_clients += 1
            except Exception as exc:
                db.rollback()
                for t in titles:
                    db.add(CollectionSendLog(company_id=cid, financial_title_id=t.id, recipient=recipient, trigger_type=trigger, status="ERRO", message=str(exc)[:1000]))
                db.commit(); failed += 1
        return RedirectResponse(f"/financeiro/cobrancas?sent={sent}&failed={failed}&clients={sent_clients}", status_code=303)


@app.get("/financeiro/cobranca/configuracao", response_class=HTMLResponse)
def cobranca_configuracao(request: Request, saved: int = 0, auto_sent: int = 0, auto_failed: int = 0, q: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        cfg = _collection_config(db, cid)
        stmt = select(Partner).where(Partner.company_id == cid, Partner.role_customer == True)
        if q.strip():
            stmt = stmt.where(or_(Partner.name.ilike(f"%{q.strip()}%"), Partner.trade_name.ilike(f"%{q.strip()}%"), Partner.cnpj_cpf.ilike(f"%{q.strip()}%")))
        customers = db.scalars(stmt.order_by(Partner.name).limit(1000)).all()
        rules = _collection_contract_rule_map(db, cid, [p.id for p in customers])
        recent = db.execute(select(CollectionSendLog, FinancialTitle).join(FinancialTitle, CollectionSendLog.financial_title_id == FinancialTitle.id).where(
            CollectionSendLog.company_id == cid
        ).order_by(CollectionSendLog.sent_at.desc()).limit(30)).all()
    return render(request, "cobranca_configuracao.html", company=company, cfg=cfg, customers=customers, rules=rules, recent=recent, q=q, saved=saved, auto_sent=auto_sent, auto_failed=auto_failed)


@app.post("/financeiro/cobranca/configuracao")
def cobranca_configuracao_salvar(request: Request, active: str = Form(""), days_before_due: int = Form(3), include_overdue: str = Form(""), resend_interval_hours: int = Form(24), subject_template: str = Form(""), body_template: str = Form(""), contract_customer_ids: list[int] = Form(default=[]), visible_customer_ids: list[int] = Form(default=[]), contract_discount_partner_ids: list[int] = Form(default=[]), contract_discount_values: list[str] = Form(default=[]), contract_discount_applications: list[str] = Form(default=[]), q: str = Form("")):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        cfg = _collection_config(db, cid)
        cfg.active = active == "1"
        cfg.days_before_due = max(0, min(int(days_before_due or 0), 60))
        cfg.include_overdue = include_overdue == "1"
        cfg.resend_interval_hours = max(1, min(int(resend_interval_hours or 24), 720))
        cfg.subject_template = subject_template.strip() or None
        cfg.body_template = body_template.strip() or None
        current = {r.partner_id:r for r in db.scalars(select(CollectionCustomerRule).where(CollectionCustomerRule.company_id == cid)).all()}
        selected = {int(x) for x in contract_customer_ids}
        visible = {int(x) for x in visible_customer_ids}
        discount_by_partner = {}
        for raw_pid, raw_value in zip(contract_discount_partner_ids, contract_discount_values):
            try:
                pid = int(raw_pid)
                value = float(str(raw_value or "0").replace(",", "."))
            except (TypeError, ValueError):
                continue
            discount_by_partner[pid] = max(0.0, min(value, 100.0))
        application_by_partner = {}
        for raw_pid, raw_app in zip(contract_discount_partner_ids, contract_discount_applications):
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            app_value = str(raw_app or "FINANCEIRO").upper()
            application_by_partner[pid] = app_value if app_value in {"FINANCEIRO", "PRECO"} else "FINANCEIRO"
        # Segurança do filtro: altera somente clientes exibidos na tela. Clientes fora da pesquisa
        # preservam a configuração já gravada. Se um POST antigo não enviar visible_customer_ids,
        # atualiza somente os explicitamente selecionados e nunca limpa contratos silenciosamente.
        if not visible:
            visible = set(selected)
        for pid in visible:
            rule = current.get(pid)
            should_have = pid in selected
            discount_percent = discount_by_partner.get(pid, 0.0) if should_have else 0.0
            application = application_by_partner.get(pid, "FINANCEIRO") if should_have else "FINANCEIRO"
            if not rule and should_have:
                db.add(CollectionCustomerRule(company_id=cid, partner_id=pid, has_collection_contract=True, contract_discount_percent=discount_percent, contract_discount_application=application))
            elif rule:
                rule.has_collection_contract = should_have
                rule.contract_discount_percent = discount_percent
                rule.contract_discount_application = application
        db.commit()
    suffix = "&q=" + quote_plus(q.strip()) if q.strip() else ""
    return RedirectResponse(f"/financeiro/cobranca/configuracao?saved=1{suffix}", status_code=303)


@app.post("/financeiro/cobranca/executar")
def cobranca_executar_agora(request: Request):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
    result = _run_automatic_collection_company(cid)
    return RedirectResponse(f"/financeiro/cobranca/configuracao?auto_sent={result['sent']}&auto_failed={result['failed']}", status_code=303)


@app.get("/financeiro", response_class=HTMLResponse)
def financeiro(request: Request, kind: str = "RECEBER", q: str = "", period: str = "all", date_from: str = "", date_to: str = "",
               date_field: str = "due", bank_filter: str = "", wallet_filter: str = "", boleto_filter: str = "", payment_filter: str = "", page: int = 1, per_page: int = 0, cols: str = "", save_view: int = 0,
               enriched: int = 0, enrich_failed: int = 0, batch_sent: int = 0, batch_failed: int = 0, batch_skipped: int = 0):
    kind = kind if kind in {"RECEBER", "PAGAR", "DESPESA"} else "RECEBER"
    date_field = date_field if date_field in {"issue", "due"} else "due"
    boleto_filter = boleto_filter if boleto_filter in {"", "DISPONIVEL", "PRONTO", "PAGO", "INDISPONIVEL", "CONTRATO"} else ""
    payment_filter = payment_filter if payment_filter in {"", "ABERTO", "PARCIAL", "VENCIDO", "PAGO", "CANCELADO"} else ""
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        column_defs, selected_cols, pp = _module_view_settings(db, request, cid, "financeiro", cols, per_page, save_view)
        if kind == "DESPESA":
            # Despesas: consulta operacional simples, sem banco/carteira/boleto.
            selected_cols = ["title_number", "partner", "issue_date", "due_date", "value", "status"]
        period, start, end = _period_bounds(period, date_from, date_to)
        stmt = select(FinancialTitle, Partner).outerjoin(Partner, FinancialTitle.partner_id == Partner.id).where(FinancialTitle.company_id == cid, FinancialTitle.kind == kind)
        count_stmt = select(func.count(FinancialTitle.id)).outerjoin(Partner, FinancialTitle.partner_id == Partner.id).where(FinancialTitle.company_id == cid, FinancialTitle.kind == kind)
        sum_stmt = select(func.sum(FinancialTitle.value)).outerjoin(Partner, FinancialTitle.partner_id == Partner.id).where(FinancialTitle.company_id == cid, FinancialTitle.kind == kind)
        balance_stmt = select(func.sum(FinancialTitle.value - FinancialTitle.paid_value)).outerjoin(Partner, FinancialTitle.partner_id == Partner.id).where(FinancialTitle.company_id == cid, FinancialTitle.kind == kind)
        if q.strip():
            like = f"%{q.strip()}%"
            cond = or_(FinancialTitle.document.ilike(like), Partner.name.ilike(like), FinancialTitle.status.ilike(like), FinancialTitle.bank.ilike(like), FinancialTitle.wallet.ilike(like))
            stmt=stmt.where(cond); count_stmt=count_stmt.where(cond); sum_stmt=sum_stmt.where(cond); balance_stmt=balance_stmt.where(cond)
        if bank_filter.strip():
            bank_like = f"%{bank_filter.strip()}%"
            stmt=stmt.where(FinancialTitle.bank.ilike(bank_like)); count_stmt=count_stmt.where(FinancialTitle.bank.ilike(bank_like)); sum_stmt=sum_stmt.where(FinancialTitle.bank.ilike(bank_like)); balance_stmt=balance_stmt.where(FinancialTitle.bank.ilike(bank_like))
        if wallet_filter.strip():
            wallet_like = f"%{wallet_filter.strip()}%"
            stmt=stmt.where(FinancialTitle.wallet.ilike(wallet_like)); count_stmt=count_stmt.where(FinancialTitle.wallet.ilike(wallet_like)); sum_stmt=sum_stmt.where(FinancialTitle.wallet.ilike(wallet_like)); balance_stmt=balance_stmt.where(FinancialTitle.wallet.ilike(wallet_like))
        date_col = FinancialTitle.issue_date if date_field == "issue" else FinancialTitle.due_date
        stmt=_apply_date_range(stmt,date_col,start,end); count_stmt=_apply_date_range(count_stmt,date_col,start,end); sum_stmt=_apply_date_range(sum_stmt,date_col,start,end); balance_stmt=_apply_date_range(balance_stmt,date_col,start,end)
        boleto_statuses = {}
        payment_statuses = {}
        if (kind == "RECEBER" and boleto_filter) or (kind == "PAGAR" and payment_filter):
            candidate_rows = db.execute(stmt.order_by(date_col.desc(), FinancialTitle.id.desc())).all()
            filtered_rows = []
            for t, p in candidate_rows:
                if kind == "RECEBER":
                    code, label = _boleto_status(db, t)
                    boleto_statuses[t.id] = {"code": code, "label": label}
                    keep = code == boleto_filter
                else:
                    code, label = _payment_status(t)
                    payment_statuses[t.id] = {"code": code, "label": label}
                    keep = code == payment_filter
                if keep:
                    filtered_rows.append((t, p))
            total_rows = len(filtered_rows)
            pages=max(1,(total_rows+pp-1)//pp); page=min(max(1,page),pages)
            rows=filtered_rows[(page-1)*pp:page*pp]
            total=sum(float(t.value or 0) for t,_ in filtered_rows)
            total_balance=sum(float(t.value or 0)-float(t.paid_value or 0) for t,_ in filtered_rows)
        else:
            total_rows=db.scalar(count_stmt) or 0; pages=max(1,(total_rows+pp-1)//pp); page=min(max(1,page),pages)
            rows=db.execute(stmt.order_by(date_col.desc(),FinancialTitle.id.desc()).offset((page-1)*pp).limit(pp)).all()
            total=db.scalar(sum_stmt) or 0
            total_balance=db.scalar(balance_stmt) or 0
            if kind == "RECEBER":
                for t,_p in rows:
                    code,label=_boleto_status(db,t); boleto_statuses[t.id]={"code":code,"label":label}
            elif kind == "PAGAR":
                for t,_p in rows:
                    code,label=_payment_status(t); payment_statuses[t.id]={"code":code,"label":label}
        links={}
        display={}
        remittance_statuses = {}
        partner_ids = [t.partner_id for t,_p in rows if t.partner_id]
        collection_contracts = _collection_contract_map(db, cid, partner_ids) if kind == "RECEBER" else {}
        bank_names, wallet_names = _finance_maps(db,cid)
        for t,p in rows:
            display[t.id]=_financial_display(db,t,p,bank_names,wallet_names)
            module, inv = _linked_invoice_for_title(db,cid,t)
            if inv:
                links[t.id]=(module,inv.id)
                if not display[t.id].get("nf_number") and getattr(inv, "number", None):
                    display[t.id]["nf_number"] = inv.number
            if kind == "RECEBER":
                rcode,rlabel = _remittance_status(db,t); remittance_statuses[t.id]={"code":rcode,"label":rlabel}
            if kind == "PAGAR" and t.id not in payment_statuses:
                code,label=_payment_status(t); payment_statuses[t.id]={"code":code,"label":label}
        params={"kind":kind,"q":q,"period":period,"date_from":date_from,"date_to":date_to,"date_field":date_field,"bank_filter":bank_filter,"wallet_filter":wallet_filter,"boleto_filter":boleto_filter,"payment_filter":payment_filter,"per_page":pp,"cols":",".join(selected_cols)}
        prev_url,next_url=_page_urls("/financeiro",page,pages,params)
    return render(request,"financeiro.html",company=company,rows=rows,kind=kind,q=q,total=total,
                  period=period,date_from=date_from,date_to=date_to,date_field=date_field,bank_filter=bank_filter,wallet_filter=wallet_filter,boleto_filter=boleto_filter,payment_filter=payment_filter,period_label=_period_label(period,start,end),
                  column_defs=column_defs,selected_cols=selected_cols,per_page=pp,page=page,pages=pages,total_rows=total_rows,
                  prev_url=prev_url,next_url=next_url,links=links,display=display,total_balance=total_balance,enriched=enriched,enrich_failed=enrich_failed,
                  boleto_statuses=boleto_statuses,payment_statuses=payment_statuses,remittance_statuses=remittance_statuses,collection_contracts=collection_contracts,batch_sent=batch_sent,batch_failed=batch_failed,batch_skipped=batch_skipped)


@app.post("/financeiro/enriquecer")
def financeiro_enriquecer(request: Request, kind: str = Form("RECEBER"), q: str = Form(""), period: str = Form("all"),
                         date_from: str = Form(""), date_to: str = Form(""), date_field: str = Form("due"),
                         per_page: int = Form(25), page: int = Form(1)):
    if kind != "RECEBER":
        return RedirectResponse("/financeiro?kind=" + quote_plus(kind), status_code=303)
    success = failed = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        period, start, end = _period_bounds(period, date_from, date_to)
        stmt = select(FinancialTitle).where(FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER")
        if q.strip():
            like = f"%{q.strip()}%"
            stmt = stmt.outerjoin(Partner, FinancialTitle.partner_id == Partner.id).where(or_(FinancialTitle.document.ilike(like), Partner.name.ilike(like)))
        date_col = FinancialTitle.issue_date if date_field == "issue" else FinancialTitle.due_date
        stmt = _apply_date_range(stmt, date_col, start, end)
        page_size = max(int(per_page or 25), 1)
        lim = min(page_size, 100)
        titles = db.scalars(stmt.order_by(date_col.desc(), FinancialTitle.id.desc()).offset(max(0,(int(page or 1)-1)*page_size)).limit(lim)).all()
        settings = get_erpflex_settings(db, cid)
        bank_names, wallet_names = _finance_maps(db, cid)
        with ERPFlexClient(settings) as client:
            # O V7.8 resolve o nome do banco a partir de /api/bancos/. Atualiza o catálogo
            # uma única vez antes de enriquecer os títulos (inclui campos SA6_ID/SA6_Desc).
            _refresh_bank_catalog(db, client, cid)
            _refresh_boleto_options(db, client, cid)
            bank_names, wallet_names = _finance_maps(db, cid)
            for title in titles:
                try:
                    detail = client.receivable_title_detail(title.erpflex_id)
                    if detail:
                        bank_id = text(deep_find(detail, ("id_banco", "banco_id", "idBanco")))
                        if bank_id and bank_id not in bank_names:
                            if _ensure_bank_detail(db, client, cid, bank_id):
                                bank_names, wallet_names = _finance_maps(db, cid)
                        _save_receivable_detail(db, title, detail, bank_names, wallet_names)
                        success += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
        db.commit()
    params = {"kind":kind,"q":q,"period":period,"date_from":date_from,"date_to":date_to,"date_field":date_field,"per_page":per_page,"page":page,"enriched":success,"enrich_failed":failed}
    return RedirectResponse("/financeiro?" + urlencode(params), status_code=303)


@app.post("/financeiro/lote")
def financeiro_lote(request: Request, title_ids: list[int] = Form([]), action: str = Form("")):
    if not title_ids:
        return RedirectResponse("/financeiro?kind=RECEBER&batch_failed=1", status_code=303)
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        titles = db.scalars(select(FinancialTitle).where(
            FinancialTitle.company_id == cid, FinancialTitle.kind == "RECEBER", FinancialTitle.id.in_(title_ids)
        ).order_by(FinancialTitle.due_date, FinancialTitle.id)).all()
        if not titles:
            return RedirectResponse("/financeiro?kind=RECEBER&batch_failed=1", status_code=303)
        if action == "imprimir_boletos":
            pages = []; failed = 0
            settings = get_erpflex_settings(db, cid)
            with ERPFlexClient(settings) as client:
                for title in titles:
                    code, _label = _boleto_status(db, title)
                    if code in {"PAGO", "CONTRATO"}:
                        failed += 1; continue
                    try:
                        html, _ids = _fetch_boleto_html(db, cid, title, client, force=False)
                        pages.append({"title": title, "html": html})
                    except Exception:
                        failed += 1
                db.commit()
            return render(request, "boletos_lote.html", company=company, pages=pages, failed=failed)
        if action == "enviar_boletos_xml":
            smtp = get_smtp_settings(db, cid)
            if not smtp.get("active") or not smtp.get("host") or not smtp.get("from_email"):
                return RedirectResponse("/financeiro?kind=RECEBER&batch_failed=" + str(len(titles)), status_code=303)
            sent = failed = skipped = 0
            settings = get_erpflex_settings(db, cid)
            with ERPFlexClient(settings) as client:
                for title in titles:
                    code, _label = _boleto_status(db, title)
                    if code in {"PAGO", "CONTRATO"}:
                        skipped += 1; continue
                    try:
                        recipient = _customer_email_for_title(db, cid, title, client)
                        if not recipient or "@" not in recipient:
                            failed += 1; continue
                        html, _ids = _fetch_boleto_html(db, cid, title, client, force=False)
                        display = _financial_display(db, title, db.get(Partner, title.partner_id) if title.partner_id else None)
                        nf = display.get("nf_number") or ""
                        xml_text, xml_filename = _sales_invoice_xml_for_title(db, cid, title)
                        subject = f"Boleto bancário - NF-e {nf}" if nf else f"Boleto bancário - {title.document or title.erpflex_id}"
                        body = "Prezados,\n\nSegue anexo o boleto bancário"
                        if xml_text: body += " e o XML da NF-e"
                        if nf: body += f" referente à NF-e {nf}"
                        if title.due_date: body += f", com vencimento em {title.due_date}"
                        body += ".\n\nAtenciosamente."
                        filename = f"boleto_NF_{nf}.html" if nf else f"boleto_{title.erpflex_id}.html"
                        _smtp_send_boleto(smtp, recipient, subject, body, html, filename, xml_text, xml_filename)
                        ac = access_context(db, request)
                        add_audit(db, ac, "BOLETO_XML_LOTE_ENVIADO", "financial_title", title.id, f"destinatário {recipient}; xml={'sim' if xml_text else 'não'}")
                        db.commit()
                        sent += 1
                    except Exception:
                        db.rollback()
                        failed += 1
            return RedirectResponse(f"/financeiro?kind=RECEBER&batch_sent={sent}&batch_failed={failed}&batch_skipped={skipped}", status_code=303)
    return RedirectResponse("/financeiro?kind=RECEBER&batch_failed=1", status_code=303)


@app.post("/financeiro/{title_id}/enriquecer")
def financeiro_enriquecer_titulo(request: Request, title_id: int):
    ok = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        title = db.scalar(select(FinancialTitle).where(FinancialTitle.company_id == cid, FinancialTitle.id == title_id).limit(1))
        if not title or title.kind != "RECEBER":
            return RedirectResponse(f"/financeiro/{title_id}", status_code=303)
        settings = get_erpflex_settings(db, cid)
        with ERPFlexClient(settings) as client:
            try:
                detail = client.receivable_title_detail(title.erpflex_id)
                if detail:
                    bank_id = text(deep_find(detail, ("id_banco", "banco_id", "idBanco")))
                    bank_names, wallet_names = _finance_maps(db, cid)
                    if bank_id and bank_id not in bank_names:
                        _refresh_bank_catalog(db, client, cid)
                    _refresh_boleto_options(db, client, cid)
                    bank_names, wallet_names = _finance_maps(db, cid)
                    _save_receivable_detail(db, title, detail, bank_names, wallet_names)
                    db.commit(); ok = 1
            except Exception:
                ok = 0
    return RedirectResponse(f"/financeiro/{title_id}?enriched={ok}", status_code=303)


@app.get("/financeiro/{title_id}/boleto", response_class=HTMLResponse)
def financeiro_boleto(request: Request, title_id: int, refresh: int = 0, sent: int = 0, send_error: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        title = db.scalar(select(FinancialTitle).where(
            FinancialTitle.company_id == cid, FinancialTitle.id == title_id, FinancialTitle.kind == "RECEBER"
        ).limit(1))
        if not title:
            return HTMLResponse("Título a receber não encontrado.", status_code=404)
        settings = get_erpflex_settings(db, cid)
        smtp = get_smtp_settings(db, cid)
        html = ""; error = ""; ids = {}
        recipient = ""
        boleto_code, boleto_label = _boleto_status(db, title)
        if boleto_code == "PAGO":
            error = "Título já pago/liquidado. Não há boleto em aberto para impressão ou reenvio."
        else:
            try:
                with ERPFlexClient(settings) as client:
                    html, ids = _fetch_boleto_html(db, cid, title, client, force=bool(refresh))
                    recipient = _customer_email_for_title(db, cid, title, client)
                    db.commit()
            except Exception as exc:
                error = str(exc)
                db.rollback()
        partner = db.get(Partner, title.partner_id) if title.partner_id else None
        display = _financial_display(db, title, partner)
        nf_number = display.get("nf_number") or ""
    return render(request, "boleto.html", company=company, title=title, display=display, boleto_html=html,
                  boleto_error=error, boleto_ids=ids, recipient=recipient, smtp=smtp, nf_number=nf_number,
                  boleto_status=boleto_label, boleto_status_code=boleto_code, sent=sent, send_error=send_error)


@app.get("/financeiro/{title_id}/boleto/arquivo", response_class=HTMLResponse)
def financeiro_boleto_arquivo(request: Request, title_id: int, imprimir: int = 0):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        title = db.scalar(select(FinancialTitle).where(
            FinancialTitle.company_id == cid, FinancialTitle.id == title_id, FinancialTitle.kind == "RECEBER"
        ).limit(1))
        if not title:
            return HTMLResponse("Título não encontrado.", status_code=404)
        code, _label = _boleto_status(db, title)
        if code == "PAGO":
            return HTMLResponse("Título já pago/liquidado. Não há boleto em aberto para impressão.", status_code=409)
        try:
            with ERPFlexClient(get_erpflex_settings(db, cid)) as client:
                html, _ids = _fetch_boleto_html(db, cid, title, client, force=False)
                db.commit()
        except Exception as exc:
            return HTMLResponse(f"Não foi possível obter o boleto: {str(exc)}", status_code=502)
    if imprimir:
        import re
        script = "<script>window.addEventListener('load',()=>window.print());</script>"
        if re.search(r"</body\s*>", html, flags=re.IGNORECASE):
            html = re.sub(r"</body\s*>", script + "</body>", html, count=1, flags=re.IGNORECASE)
        else:
            html += script
    return HTMLResponse(html)


@app.post("/financeiro/{title_id}/boleto/enviar")
def financeiro_boleto_enviar(request: Request, title_id: int, recipient: str = Form("")):
    recipient = (recipient or "").strip()
    if not recipient or "@" not in recipient:
        return RedirectResponse(f"/financeiro/{title_id}/boleto?send_error=" + quote_plus("Informe um e-mail válido."), status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        title = db.scalar(select(FinancialTitle).where(
            FinancialTitle.company_id == cid, FinancialTitle.id == title_id, FinancialTitle.kind == "RECEBER"
        ).limit(1))
        if not title:
            return HTMLResponse("Título não encontrado.", status_code=404)
        smtp = get_smtp_settings(db, cid)
        if not smtp.get("active") or not smtp.get("host") or not smtp.get("from_email"):
            return RedirectResponse(f"/financeiro/{title_id}/boleto?send_error=" + quote_plus("Configure o SMTP em Integrações antes de reenviar o boleto."), status_code=303)
        try:
            with ERPFlexClient(get_erpflex_settings(db, cid)) as client:
                html, _ids = _fetch_boleto_html(db, cid, title, client, force=False)
                display = _financial_display(db, title, db.get(Partner, title.partner_id) if title.partner_id else None)
                nf = display.get("nf_number") or ""
                subject = f"Boleto bancário - NF-e {nf}" if nf else f"Boleto bancário - {title.document or title.erpflex_id}"
                body = "Prezados,\n\nSegue anexo o boleto bancário referente ao título"
                if nf: body += f" da NF-e {nf}"
                if title.due_date: body += f", com vencimento em {title.due_date}"
                body += ".\n\nAtenciosamente."
                filename = f"boleto_NF_{nf}.html" if nf else f"boleto_{title.erpflex_id}.html"
                xml_text, xml_filename = _sales_invoice_xml_for_title(db, cid, title)
                _smtp_send_boleto(smtp, recipient, subject, body, html, filename, xml_text, xml_filename)
                ac = access_context(db, request)
                add_audit(db, ac, "BOLETO_REENVIADO", "financial_title", title.id, f"destinatário {recipient}")
                db.commit()
            return RedirectResponse(f"/financeiro/{title_id}/boleto?sent=1", status_code=303)
        except Exception as exc:
            db.rollback()
            return RedirectResponse(f"/financeiro/{title_id}/boleto?send_error=" + quote_plus(str(exc)[:400]), status_code=303)


@app.get("/financeiro/{title_id}", response_class=HTMLResponse)
def financeiro_detalhe(request: Request, title_id: int, enriched: int = 0):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        row=db.execute(select(FinancialTitle,Partner).outerjoin(Partner,FinancialTitle.partner_id==Partner.id)
                       .where(FinancialTitle.company_id==cid,FinancialTitle.id==title_id)).first()
        if not row:
            return HTMLResponse("Título não encontrado.",status_code=404)
        title,partner=row
        payload=_load_raw_payload(db,title.raw_record_id)
        bank_names, wallet_names = _finance_maps(db,cid)
        display=_financial_display(db,title,partner,bank_names,wallet_names)
        linked_module,linked_inv=_linked_invoice_for_title(db,cid,title)
    return render(request,"financeiro_detalhe.html",company=company,title=title,partner=partner,payload=payload,display=display,
                  linked_module=linked_module,linked_inv=linked_inv,enriched=enriched)


def _delivery_rows(db, cid: int, *, status: str = "", region: str = "", responsible_id: int = 0, q: str = "", limit: int = 500):
    stmt = (select(Delivery, SalesInvoice, Partner, DeliveryAssignment, Responsible)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .outerjoin(DeliveryAssignment, DeliveryAssignment.delivery_id == Delivery.id)
            .outerjoin(Responsible, DeliveryAssignment.responsible_id == Responsible.id)
            .where(Delivery.company_id == cid))
    if status:
        stmt = stmt.where(Delivery.status == status)
    if region:
        stmt = stmt.where(Delivery.region == region)
    if responsible_id:
        stmt = stmt.where(DeliveryAssignment.responsible_id == responsible_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(SalesInvoice.number.ilike(like), Partner.name.ilike(like),
                              SalesInvoice.delivery_city.ilike(like), SalesInvoice.delivery_district.ilike(like)))
    return db.execute(stmt.order_by(Delivery.id.desc()).limit(limit)).all()


def _active_logistic_catalogs(db, cid: int):
    responsibles = db.scalars(select(Responsible).where(Responsible.company_id == cid, Responsible.active.is_(True)).order_by(Responsible.name)).all()
    regions = db.scalars(select(Region).where(Region.company_id == cid, Region.active.is_(True)).order_by(Region.sort_order, Region.name)).all()
    boxes = db.scalars(select(BoxType).where(BoxType.company_id == cid, BoxType.active.is_(True)).order_by(BoxType.sort_order, BoxType.name)).all()
    return responsibles, regions, boxes


def _set_delivery_status(db, cid: int, delivery: Delivery, new_status: str, note: str = "", movement_type: str = "STATUS"):
    old = delivery.status
    delivery.status = new_status
    db.add(DeliveryMovement(company_id=cid, delivery_id=delivery.id, movement_type=movement_type,
                            old_status=old, new_status=new_status, note=(note or None)))


@app.get("/logistica/inicio", response_class=HTMLResponse)
def logistica_inicio(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        stats = dict(db.execute(select(Delivery.status, func.count(Delivery.id)).where(Delivery.company_id == cid).group_by(Delivery.status)).all())
        total_routes = db.scalar(select(func.count(Route.id)).where(Route.company_id == cid)) or 0
        active_responsibles = db.scalar(select(func.count(Responsible.id)).where(Responsible.company_id == cid, Responsible.active.is_(True))) or 0
    return render(request, "logistica_inicio.html", company=company, stats=stats, total_routes=total_routes, active_responsibles=active_responsibles)


@app.get("/logistica", response_class=HTMLResponse)
def logistica(request: Request, status: str = "", region: str = "", responsible_id: int = 0, q: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = _delivery_rows(db, cid, status=status, region=region, responsible_id=responsible_id, q=q)
        responsibles, regions, boxes = _active_logistic_catalogs(db, cid)
        stats = dict(db.execute(select(Delivery.status, func.count(Delivery.id)).where(Delivery.company_id == cid).group_by(Delivery.status)).all())
    return render(request, "logistica.html", company=company, rows=rows, status=status, region=region,
                  responsible_id=responsible_id, q=q, responsibles=responsibles, regions=regions, boxes=boxes, stats=stats)


@app.post("/logistica/{delivery_id}/editar")
def editar_entrega(request: Request, delivery_id: int, region: str = Form(""), responsible_id: int = Form(0),
                   box_type: str = Form(""), volumes: float = Form(0), notes: str = Form(""),
                   remember_rule: str | None = Form(None)):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        delivery = db.get(Delivery, delivery_id)
        if not delivery or delivery.company_id != cid:
            return JSONResponse({"error": "entrega não encontrada"}, status_code=404)
        invoice = db.get(SalesInvoice, delivery.sales_invoice_id)
        partner = db.get(Partner, invoice.customer_id) if invoice and invoice.customer_id else None
        delivery.region = region.strip() or None
        delivery.box_type = box_type.strip() or None
        delivery.volumes = max(0, volumes or 0)
        delivery.notes = notes.strip() or None
        assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.delivery_id == delivery.id).limit(1))
        if responsible_id:
            resp = db.get(Responsible, responsible_id)
            if not resp or resp.company_id != cid:
                return JSONResponse({"error": "responsável inválido"}, status_code=400)
            if assignment:
                assignment.responsible_id = resp.id
                assignment.assigned_at = datetime.utcnow()
            else:
                db.add(DeliveryAssignment(company_id=cid, delivery_id=delivery.id, responsible_id=resp.id))
            delivery.responsible = resp.name
            delivery.responsible_type = resp.kind
        elif assignment:
            db.delete(assignment)
            delivery.responsible = None
            delivery.responsible_type = None
        if remember_rule and partner:
            rule = None
            if partner.cnpj_cpf:
                rule = db.scalar(select(DeliveryRule).where(DeliveryRule.company_id == cid, DeliveryRule.customer_cnpj == partner.cnpj_cpf).limit(1))
            if not rule:
                rule = DeliveryRule(company_id=cid, customer_cnpj=partner.cnpj_cpf, customer_name=partner.name)
                db.add(rule)
            rule.customer_name = partner.name
            rule.region = delivery.region
            rule.responsible_id = responsible_id or None
            rule.box_type = delivery.box_type
            rule.active = True
        db.commit()
    return RedirectResponse("/logistica", status_code=303)

def _assign_delivery(db, cid: int, delivery: Delivery, responsible_id: int | None):
    assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.delivery_id == delivery.id).limit(1))
    if responsible_id:
        resp = db.get(Responsible, responsible_id)
        if not resp or resp.company_id != cid or not resp.active:
            raise ValueError("Responsável inválido")
        if assignment:
            assignment.responsible_id = resp.id
            assignment.assigned_at = datetime.utcnow()
        else:
            db.add(DeliveryAssignment(company_id=cid, delivery_id=delivery.id, responsible_id=resp.id))
        delivery.responsible = resp.name
        delivery.responsible_type = resp.kind
        return resp
    if assignment:
        db.delete(assignment)
    delivery.responsible = None
    delivery.responsible_type = None
    return None


def _remember_delivery_rule(db, cid: int, delivery: Delivery, invoice: SalesInvoice, partner: Partner | None, responsible_id: int | None):
    if not partner:
        return
    rule = None
    if partner.cnpj_cpf:
        rule = db.scalar(select(DeliveryRule).where(DeliveryRule.company_id == cid, DeliveryRule.customer_cnpj == partner.cnpj_cpf).order_by(DeliveryRule.id.desc()).limit(1))
    if not rule and partner.name:
        rule = db.scalar(select(DeliveryRule).where(DeliveryRule.company_id == cid, func.lower(DeliveryRule.customer_name) == partner.name.lower()).order_by(DeliveryRule.id.desc()).limit(1))
    if not rule:
        rule = DeliveryRule(company_id=cid, customer_cnpj=partner.cnpj_cpf, customer_name=partner.name)
        db.add(rule)
    rule.customer_cnpj = partner.cnpj_cpf
    rule.customer_name = partner.name
    rule.region = delivery.region
    rule.responsible_id = responsible_id or None
    rule.box_type = delivery.box_type
    rule.active = True


def _remember_region_rule(db, cid: int, partner: Partner | None, region: str):
    """Memoriza somente a região do cliente, preservando motorista/caixa já cadastrados."""
    if not partner or not region.strip():
        return
    rule = None
    if partner.cnpj_cpf:
        rule = db.scalar(select(DeliveryRule).where(
            DeliveryRule.company_id == cid, DeliveryRule.customer_cnpj == partner.cnpj_cpf
        ).order_by(DeliveryRule.id.desc()).limit(1))
    if not rule and partner.name:
        rule = db.scalar(select(DeliveryRule).where(
            DeliveryRule.company_id == cid, func.lower(DeliveryRule.customer_name) == partner.name.lower()
        ).order_by(DeliveryRule.id.desc()).limit(1))
    if not rule:
        rule = DeliveryRule(company_id=cid, customer_cnpj=partner.cnpj_cpf, customer_name=partner.name)
        db.add(rule)
    rule.customer_cnpj = partner.cnpj_cpf
    rule.customer_name = partner.name
    rule.region = region.strip()
    rule.active = True


def _routing_rows(db, cid: int, *, region: str = "", responsible_id: int = 0, q: str = "", include_routed: bool = False, limit: int = 2000):
    stmt = (select(Delivery, SalesInvoice, Partner, DeliveryAssignment, Responsible)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .outerjoin(DeliveryAssignment, DeliveryAssignment.delivery_id == Delivery.id)
            .outerjoin(Responsible, DeliveryAssignment.responsible_id == Responsible.id)
            .where(Delivery.company_id == cid, Delivery.status.in_(["PENDENTE", "REPROGRAMADA"])))
    if not include_routed:
        active_ids = (select(RouteStop.delivery_id).join(Route, RouteStop.route_id == Route.id)
                      .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"])))
        stmt = stmt.where(~Delivery.id.in_(active_ids))
    if region:
        stmt = stmt.where(Delivery.region == region)
    if responsible_id == -1:
        stmt = stmt.where(DeliveryAssignment.id.is_(None))
    elif responsible_id > 0:
        stmt = stmt.where(DeliveryAssignment.responsible_id == responsible_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(SalesInvoice.number.ilike(like), Partner.name.ilike(like), Partner.trade_name.ilike(like),
                              SalesInvoice.delivery_city.ilike(like), SalesInvoice.delivery_district.ilike(like),
                              SalesInvoice.delivery_address.ilike(like), Partner.delivery_address.ilike(like),
                              Partner.delivery_district.ilike(like), Partner.delivery_city.ilike(like),
                              Partner.address.ilike(like), Partner.district.ilike(like), Partner.city.ilike(like)))
    return db.execute(stmt.order_by(Delivery.region, Responsible.name, SalesInvoice.number, Delivery.id).limit(limit)).all()


def _routing_reference_date(invoice: SalesInvoice) -> tuple[date | None, str]:
    """Data operacional da NF no roteirizador.

    Prioriza previsão/entrega. Quando ela não existe, usa a emissão apenas como
    referência explícita (nunca de forma silenciosa). Isso permite trabalhar
    com uma única data por tela e reduz o risco de misturar cargas de períodos
    diferentes.
    """
    forecast = _date_value(invoice.forecast_date)
    if forecast:
        return forecast, "Previsão/entrega"
    issue = _date_value(invoice.issue_date)
    if issue:
        return issue, "Emissão (sem previsão)"
    return None, "Sem data"


def _routing_rows_for_date(rows, operational_date: date | None, *, undated: bool = False):
    filtered = []
    for row in rows:
        _delivery, invoice, _partner, _assignment, _responsible = row
        ref_date, _source = _routing_reference_date(invoice)
        if undated:
            if ref_date is None:
                filtered.append(row)
        elif operational_date and ref_date == operational_date:
            filtered.append(row)
    return filtered


def _routing_date_meta(invoice: SalesInvoice, today: date) -> dict:
    ref_date, source = _routing_reference_date(invoice)
    issue = _date_value(invoice.issue_date)
    forecast = _date_value(invoice.forecast_date)
    def br(value: date | None) -> str:
        return value.strftime("%d/%m/%Y") if value else "—"
    if ref_date is None:
        relation = "sem-data"
    elif ref_date < today:
        relation = "anterior"
    elif ref_date > today:
        relation = "futura"
    else:
        relation = "hoje"
    return {
        "ref_iso": ref_date.isoformat() if ref_date else "",
        "ref_br": br(ref_date),
        "source": source,
        "issue_br": br(issue),
        "forecast_br": br(forecast),
        "relation": relation,
    }


def _active_route_rows(db, cid: int, delivery_id: int):
    return db.execute(
        select(RouteStop, Route)
        .join(Route, RouteStop.route_id == Route.id)
        .where(
            Route.company_id == cid,
            RouteStop.delivery_id == delivery_id,
            Route.status.in_(["PLANEJADO", "EM ROTA"]),
        )
        .order_by(Route.id.desc())
    ).all()


def _renumber_route(db, route_id: int):
    stops = db.scalars(select(RouteStop).where(RouteStop.route_id == route_id).order_by(RouteStop.stop_order, RouteStop.id)).all()
    for order, stop in enumerate(stops, 1):
        stop.stop_order = order


def _remove_from_active_routes(db, cid: int, delivery_id: int):
    """Retira a entrega da roteirização ativa sem apagar o histórico de movimentos."""
    affected = []
    for stop, route in _active_route_rows(db, cid, delivery_id):
        affected.append(route)
        db.delete(stop)
        db.flush()
        _renumber_route(db, route.id)
        remaining = db.scalar(select(func.count(RouteStop.id)).where(RouteStop.route_id == route.id)) or 0
        if remaining == 0:
            if route.status == "PLANEJADO":
                cost = db.scalar(select(RouteCost).where(RouteCost.route_id == route.id).limit(1))
                if cost:
                    db.delete(cost)
                db.delete(route)
            elif route.status == "EM ROTA":
                route.status = "FINALIZADO"
                route.finished_at = datetime.utcnow()
    return affected


def _apply_delivery_closeout(db, cid: int, delivery: Delivery, new_status: str, note: str = "", occurrence_type: str = "Ocorrência"):
    active_routes = _active_route_rows(db, cid, delivery.id)
    if not active_routes:
        return False
    assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.delivery_id == delivery.id).limit(1))
    _set_delivery_status(db, cid, delivery, new_status, note, "BAIXA")
    if new_status == "OCORRENCIA":
        db.add(DeliveryOccurrence(
            company_id=cid,
            delivery_id=delivery.id,
            responsible_id=assignment.responsible_id if assignment else None,
            occurrence_type=occurrence_type.strip() or "Ocorrência",
            note=note.strip() or None,
        ))
    if new_status == "REPROGRAMADA":
        _remove_from_active_routes(db, cid, delivery.id)
        db.add(DeliveryMovement(
            company_id=cid,
            delivery_id=delivery.id,
            movement_type="RETIRADA_ROTEIRO_REPROGRAMACAO",
            old_status="REPROGRAMADA",
            new_status="REPROGRAMADA",
            note="Entrega retirada do roteiro ativo para nova roteirização",
        ))
    return True


@app.get("/roteirizar", response_class=HTMLResponse)
def roteirizar(request: Request, region: str = "", q: str = "", operational_date: str = "", undated: int = 0, msg: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        today_obj = date.today()
        show_undated = bool(undated)
        selected_date = None if show_undated else (_date_value(operational_date) or today_obj)

        # A tela nunca mistura datas: todo o universo exibido é filtrado pela
        # mesma data operacional (previsão/entrega; emissão somente como fallback).
        all_pending_rows = _routing_rows(db, cid, region="", responsible_id=0, q="", limit=5000)
        searched_all_regions = _routing_rows(db, cid, region="", responsible_id=0, q=q, limit=5000)
        searched_region = _routing_rows(db, cid, region=region, responsible_id=0, q=q, limit=5000)
        card_rows = _routing_rows_for_date(searched_all_regions, selected_date, undated=show_undated)
        rows = _routing_rows_for_date(searched_region, selected_date, undated=show_undated)

        responsibles, regions, boxes = _active_logistic_catalogs(db, cid)
        zone_counts: dict[str, int] = {}
        for delivery, _inv, _p, _assignment, _rsp in card_rows:
            zone = (delivery.region or "A Classificar").strip() or "A Classificar"
            zone_counts[zone] = zone_counts.get(zone, 0) + 1
        order_map = {r.name: (r.sort_order, r.name.lower()) for r in regions}
        region_cards = [
            {"name": name, "count": count}
            for name, count in sorted(
                zone_counts.items(),
                key=lambda item: order_map.get(item[0], (9999, item[0].lower())),
            )
            if count > 0
        ]

        date_counts: dict[str, int] = {}
        undated_count = 0
        past_count = 0
        future_count = 0
        today_count = 0
        for _delivery, invoice, _p, _assignment, _rsp in all_pending_rows:
            ref_date, _source = _routing_reference_date(invoice)
            if ref_date is None:
                undated_count += 1
                continue
            iso = ref_date.isoformat()
            date_counts[iso] = date_counts.get(iso, 0) + 1
            if ref_date < today_obj:
                past_count += 1
            elif ref_date > today_obj:
                future_count += 1
            else:
                today_count += 1
        date_options = [
            {"iso": iso, "label": datetime.strptime(iso, "%Y-%m-%d").strftime("%d/%m/%Y"), "count": count}
            for iso, count in sorted(date_counts.items(), reverse=True)
        ]
        date_meta = {d.id: _routing_date_meta(inv, today_obj) for d, inv, _p, _a, _r in rows}

        total_volumes = sum((d.volumes or inv.volumes or 0) for d, inv, _p, _a, _r in rows)
        total_value = sum((inv.total or 0) for _d, inv, _p, _a, _r in rows)
        unassigned = sum(1 for _d, _inv, _p, a, _r in rows if not a)
        alerts = sum(1 for d, inv, p, _a, _r in rows if alerta_endereco(inv.carrier, inv.carrier2) or "VERIFICAR ENDEREÇO" in (d.notes or "").upper() or not endereco_entrega_efetivo(inv, p).get("complete"))

        selected_date_iso = selected_date.isoformat() if selected_date else ""
        selected_date_label = selected_date.strftime("%d/%m/%Y") if selected_date else "SEM DATA"
        selected_is_today = bool(selected_date == today_obj and not show_undated)
        route_date_default = (selected_date if selected_date and selected_date >= today_obj else today_obj).isoformat()
    return render(
        request, "roteirizar.html", company=company, rows=rows, responsibles=responsibles, regions=regions, boxes=boxes,
        region=region, q=q, msg=msg, total_volumes=total_volumes, total_value=total_value,
        unassigned=unassigned, alerts=alerts, today=today_obj.isoformat(), route_date_default=route_date_default,
        zone_counts=zone_counts, region_cards=region_cards, card_total=len(card_rows),
        operational_date=selected_date_iso, selected_date_label=selected_date_label, show_undated=show_undated,
        selected_is_today=selected_is_today, date_options=date_options, date_counts=date_counts,
        today_count=today_count, past_count=past_count, future_count=future_count, undated_count=undated_count,
        date_meta=date_meta, total_pending=len(all_pending_rows),
    )


def _roteirizar_redirect(msg: str = "", region: str = "", q: str = "", operational_date: str = "", undated: bool = False) -> RedirectResponse:
    params = []
    if region.strip():
        params.append(f"region={quote_plus(region.strip())}")
    if q.strip():
        params.append(f"q={quote_plus(q.strip())}")
    if undated:
        params.append("undated=1")
    elif operational_date.strip():
        params.append(f"operational_date={quote_plus(operational_date.strip())}")
    if msg:
        params.append(f"msg={quote_plus(msg)}")
    target = "/roteirizar" + ("?" + "&".join(params) if params else "")
    return RedirectResponse(target, status_code=303)


@app.post("/roteirizar/lote")
def roteirizar_lote(request: Request, delivery_ids: list[int] = Form([]), region: str = Form(""),
                    box_type: str = Form(""), remember_rule: str | None = Form(None),
                    return_region: str = Form(""), return_q: str = Form(""),
                    return_operational_date: str = Form(""), return_undated: str = Form("")):
    if not delivery_ids:
        return _roteirizar_redirect("selecione", return_region, return_q, return_operational_date, bool(return_undated))
    changed = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        deliveries = db.scalars(select(Delivery).where(Delivery.company_id == cid, Delivery.id.in_(delivery_ids))).all()
        for delivery in deliveries:
            invoice = db.get(SalesInvoice, delivery.sales_invoice_id)
            partner = db.get(Partner, invoice.customer_id) if invoice and invoice.customer_id else None
            if region.strip():
                delivery.region = region.strip()
            if box_type.strip():
                delivery.box_type = box_type.strip()
            assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.delivery_id == delivery.id).limit(1))
            resp_id_for_rule = assignment.responsible_id if assignment else None
            if remember_rule and invoice:
                _remember_delivery_rule(db, cid, delivery, invoice, partner, resp_id_for_rule)
            db.add(DeliveryMovement(company_id=cid, delivery_id=delivery.id, movement_type="AJUSTE_LOGISTICA",
                                    old_status=delivery.status, new_status=delivery.status,
                                    note="Ajuste em lote no Roteirizador"))
            changed += 1
        db.commit()
    return _roteirizar_redirect(f"alteradas-{changed}", return_region, return_q, return_operational_date, bool(return_undated))


@app.post("/roteirizar/classificar-regiao")
def classificar_regiao_selecionadas(
    request: Request, delivery_ids: list[int] = Form([]), region: str = Form(""),
    remember_region: str | None = Form(None), return_region: str = Form(""), return_q: str = Form(""),
    return_operational_date: str = Form(""), return_undated: str = Form("")
):
    if not delivery_ids:
        return _roteirizar_redirect("selecione", return_region, return_q, return_operational_date, bool(return_undated))
    if not region.strip():
        return _roteirizar_redirect("selecione-regiao", return_region, return_q, return_operational_date, bool(return_undated))
    changed = 0
    memorized = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        valid_region = db.scalar(select(Region).where(
            Region.company_id == cid, Region.active.is_(True), Region.name == region.strip()
        ).limit(1))
        if not valid_region:
            return _roteirizar_redirect("selecione-regiao", return_region, return_q, return_operational_date, bool(return_undated))
        rows = db.execute(
            select(Delivery, SalesInvoice, Partner)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .where(Delivery.company_id == cid, Delivery.id.in_(delivery_ids), Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]))
        ).all()
        for delivery, invoice, partner in rows:
            old_region = delivery.region
            delivery.region = valid_region.name
            db.add(DeliveryMovement(
                company_id=cid, delivery_id=delivery.id, movement_type="CLASSIFICACAO_REGIAO",
                old_status=delivery.status, new_status=delivery.status,
                note=f"Região: {old_region or 'A Classificar'} → {valid_region.name}",
            ))
            if remember_region and partner:
                _remember_region_rule(db, cid, partner, valid_region.name)
                memorized += 1
            changed += 1
        db.commit()
    suffix = f"regiao-{changed}-{memorized}"
    return _roteirizar_redirect(suffix, return_region, return_q, return_operational_date, bool(return_undated))


@app.post("/roteirizar/classificar-regiao-uma")
def classificar_regiao_uma(
    request: Request, delivery_id: int = Form(...), region: str = Form(""),
    remember_region: str | None = Form(None), return_region: str = Form(""), return_q: str = Form(""),
    return_operational_date: str = Form(""), return_undated: str = Form("")
):
    """Informa/corrige a região de uma NF sem interferir nas demais seleções da tela."""
    if not region.strip():
        return _roteirizar_redirect("selecione-regiao", return_region, return_q, return_operational_date, bool(return_undated))
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        valid_region = db.scalar(select(Region).where(
            Region.company_id == cid, Region.active.is_(True), Region.name == region.strip()
        ).limit(1))
        if not valid_region:
            return _roteirizar_redirect("selecione-regiao", return_region, return_q, return_operational_date, bool(return_undated))
        row = db.execute(
            select(Delivery, SalesInvoice, Partner)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .where(Delivery.company_id == cid, Delivery.id == delivery_id, Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]))
        ).first()
        if not row:
            return _roteirizar_redirect("entrega-indisponivel", return_region, return_q, return_operational_date, bool(return_undated))
        delivery, invoice, partner = row
        if _active_route_rows(db, cid, delivery.id):
            return _roteirizar_redirect("entrega-ja-roteirizada", return_region, return_q, return_operational_date, bool(return_undated))
        old_region = delivery.region
        delivery.region = valid_region.name
        db.add(DeliveryMovement(
            company_id=cid, delivery_id=delivery.id, movement_type="CLASSIFICACAO_REGIAO",
            old_status=delivery.status, new_status=delivery.status,
            note=f"Região: {old_region or 'A Classificar'} → {valid_region.name}",
        ))
        memorized = 0
        if remember_region and partner:
            _remember_region_rule(db, cid, partner, valid_region.name)
            memorized = 1
        db.commit()
    return _roteirizar_redirect(f"regiao-1-{memorized}", return_region, return_q, return_operational_date, bool(return_undated))


@app.post("/roteirizar/reclassificar")
def reclassificar_pendentes(request: Request, return_region: str = Form(""), return_q: str = Form(""),
                            return_operational_date: str = Form(""), return_undated: str = Form("")):
    changed = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        rows = db.execute(select(Delivery, SalesInvoice, RawRecord, Partner)
                          .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                          .outerjoin(RawRecord, SalesInvoice.raw_record_id == RawRecord.id)
                          .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                          .where(Delivery.company_id == cid, Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]))).all()
        for delivery, inv, raw, partner in rows:
            if delivery.region and delivery.region not in {"A Classificar", "Outras Regiões"}:
                continue
            special = regiao_especial(inv.carrier, inv.carrier2)
            channel = raw_channel(raw.payload_json if raw else None)
            eff_addr = endereco_entrega_efetivo(inv, partner)
            new_region = special or classificar_regiao(eff_addr.get("city"), eff_addr.get("district"), eff_addr.get("zip"), channel)
            if new_region and new_region != delivery.region:
                delivery.region = new_region
                changed += 1
            alert = alerta_endereco(inv.carrier, inv.carrier2)
            if alert and alert not in (delivery.notes or "").upper():
                delivery.notes = ((delivery.notes or "") + (" | " if delivery.notes else "") + alert).strip()
            if new_region == "COLETA":
                assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.delivery_id == delivery.id).limit(1))
                if not assignment:
                    coleta = db.scalar(select(Responsible).where(Responsible.company_id == cid, Responsible.name == "COLETA", Responsible.active.is_(True)).limit(1))
                    if coleta:
                        _assign_delivery(db, cid, delivery, coleta.id)
        db.commit()
    return _roteirizar_redirect(f"reclassificadas-{changed}", return_region, return_q, return_operational_date, bool(return_undated))


@app.post("/roteirizar/criar-roteiro")
def criar_roteiro_selecionado(
    request: Request, delivery_ids: list[int] = Form([]), responsible_id: int = Form(0),
    route_date: str = Form(...), remember_rule: str | None = Form(None),
    return_region: str = Form(""), return_q: str = Form(""),
    return_operational_date: str = Form(""), return_undated: str = Form("")
):
    if not delivery_ids:
        return _roteirizar_redirect("selecione", return_region, return_q, return_operational_date, bool(return_undated))
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        resp = db.get(Responsible, responsible_id)
        if not resp or resp.company_id != cid or not resp.active:
            return _roteirizar_redirect("selecione-motorista", return_region, return_q, return_operational_date, bool(return_undated))
        if resp.kind in {"Motorista Interno", "Motorista Externo"} and _driver_document_status(db, cid, resp.id).get("block"):
            return _roteirizar_redirect("documento-vencido", return_region, return_q, return_operational_date, bool(return_undated))
        active_ids = set(db.scalars(select(RouteStop.delivery_id).join(Route, RouteStop.route_id == Route.id)
                                    .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"]))).all())
        candidates = db.execute(select(Delivery, SalesInvoice, Partner)
                                .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                                .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                                .where(Delivery.company_id == cid, Delivery.id.in_(delivery_ids),
                                       Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]))
                                .order_by(Delivery.region, SalesInvoice.number, Delivery.id)).all()
        candidates = [(d, inv, partner) for d, inv, partner in candidates if d.id not in active_ids]
        if not candidates:
            return _roteirizar_redirect("sem-entregas", return_region, return_q, return_operational_date, bool(return_undated))

        # Proteção operacional: mesmo que alguém manipule o formulário, uma
        # roteirização não pode receber NFs de outra data operacional.
        expected_undated = bool(return_undated)
        expected_date = None if expected_undated else (_date_value(return_operational_date) or date.today())
        candidate_dates = []
        for _delivery, invoice, _partner in candidates:
            ref_date, _source = _routing_reference_date(invoice)
            candidate_dates.append(ref_date)
            if expected_undated:
                if ref_date is not None:
                    return _roteirizar_redirect("periodo-invalido", return_region, return_q, return_operational_date, True)
            elif ref_date != expected_date:
                return _roteirizar_redirect("periodo-invalido", return_region, return_q, return_operational_date, False)
        if len(set(candidate_dates)) > 1:
            return _roteirizar_redirect("periodo-misto", return_region, return_q, return_operational_date, expected_undated)

        # Um motorista/data deve ficar concentrado em um roteiro PLANEJADO.
        # Isso evita fragmentar a operação quando o operador roteiriza zona por zona.
        route = db.scalar(select(Route).where(
            Route.company_id == cid, Route.responsible_id == resp.id,
            Route.route_date == route_date, Route.status == "PLANEJADO"
        ).order_by(Route.id.desc()).limit(1))
        if not route:
            route = Route(company_id=cid, responsible_id=resp.id, route_date=route_date, status="PLANEJADO")
            db.add(route)
            db.flush()
            db.add(RouteCost(company_id=cid, route_id=route.id, charge_type=resp.default_freight_type,
                             freight_value=resp.default_freight_value or 0, freight_percent=resp.default_freight_percent))
        next_order = (db.scalar(select(func.max(RouteStop.stop_order)).where(RouteStop.route_id == route.id)) or 0) + 1
        for offset, (delivery, inv, partner) in enumerate(candidates):
            order = next_order + offset
            _assign_delivery(db, cid, delivery, resp.id)
            if remember_rule:
                _remember_delivery_rule(db, cid, delivery, inv, partner, resp.id)
            db.add(RouteStop(route_id=route.id, delivery_id=delivery.id, stop_order=order))
            db.add(DeliveryMovement(company_id=cid, delivery_id=delivery.id, movement_type="ROTEIRIZADA",
                                    old_status=delivery.status, new_status=delivery.status,
                                    note=f"Roteiro #{route.id} - {resp.name} - ordem {order}"))
        routed_count = len(candidates)
        db.commit()
    # O operador volta à mesma zona para continuar roteirizando as notas restantes.
    return _roteirizar_redirect(f"roteirizadas-{routed_count}", return_region, return_q, return_operational_date, bool(return_undated))


@app.get("/importar-logistica", response_class=HTMLResponse)
def importar_logistica_page(request: Request, msg: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        history = db.scalars(select(LogisticsImport).where(LogisticsImport.company_id == cid).order_by(LogisticsImport.id.desc()).limit(30)).all()
    return render(request, "importar_logistica.html", company=company, history=history, msg=msg)


@app.post("/importar-logistica")
async def importar_logistica(request: Request, arquivo: UploadFile = File(...)):
    filename = (arquivo.filename or "arquivo").strip()
    data = await arquivo.read()
    max_bytes = int(os.getenv("MAX_UPLOAD_MB", "25")) * 1024 * 1024
    if len(data) > max_bytes:
        return RedirectResponse("/importar-logistica?msg=arquivo-grande", status_code=303)
    try:
        with SessionLocal() as db:
            cid, _company = company_context(db, request)
            stats = import_logistics_file(db, cid, filename, data)
            db.commit()
        return RedirectResponse(f"/importar-logistica?msg=ok-{stats['invoices']}-{len(stats['errors'])}", status_code=303)
    except Exception as exc:
        return render(request, "importar_logistica.html", company=None, history=[], msg="", error=str(exc))


@app.get("/entregas/{delivery_id}", response_class=HTMLResponse)
def entrega_detalhe(request: Request, delivery_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        row = db.execute(select(Delivery, SalesInvoice, Partner, DeliveryAssignment, Responsible)
                         .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                         .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                         .outerjoin(DeliveryAssignment, DeliveryAssignment.delivery_id == Delivery.id)
                         .outerjoin(Responsible, DeliveryAssignment.responsible_id == Responsible.id)
                         .where(Delivery.company_id == cid, Delivery.id == delivery_id)).first()
        if not row:
            return HTMLResponse("Entrega não encontrada", status_code=404)
        delivery, invoice, partner, assignment, responsible = row
        movements = db.scalars(select(DeliveryMovement).where(DeliveryMovement.delivery_id == delivery.id).order_by(DeliveryMovement.id.desc()).limit(100)).all()
        occurrences = db.scalars(select(DeliveryOccurrence).where(DeliveryOccurrence.delivery_id == delivery.id).order_by(DeliveryOccurrence.id.desc()).limit(100)).all()
        occurrence_ids = [o.id for o in occurrences]
        photos_by_occurrence = {}
        if occurrence_ids:
            for photo in db.scalars(select(DeliveryOccurrencePhoto).where(DeliveryOccurrencePhoto.occurrence_id.in_(occurrence_ids)).order_by(DeliveryOccurrencePhoto.id)).all():
                photos_by_occurrence.setdefault(photo.occurrence_id, []).append(photo)
        notices = db.scalars(select(DeliveryNotice).where(DeliveryNotice.company_id == cid, DeliveryNotice.delivery_id == delivery.id).order_by(DeliveryNotice.id.desc()).limit(100)).all()
        routes = db.execute(select(Route, RouteStop, Responsible)
                            .join(RouteStop, RouteStop.route_id == Route.id)
                            .join(Responsible, Route.responsible_id == Responsible.id)
                            .where(RouteStop.delivery_id == delivery.id).order_by(Route.id.desc())).all()
    return render(request, "entrega_detalhe.html", company=company, delivery=delivery, invoice=invoice, partner=partner,
                  assignment=assignment, responsible=responsible, movements=movements, occurrences=occurrences, routes=routes,
                  photos_by_occurrence=photos_by_occurrence, notices=notices)


def _dashboard_aggregates(rows):
    total = {"nfs": len(rows), "volumes": 0.0, "value": 0.0, "cost": 0.0, "km": 0.0}
    by_region = {}
    by_resp = {}
    status = {}
    matrix = {}
    for d, inv, p, a, rsp in rows:
        vol = float(d.volumes or inv.volumes or 0)
        value = float(inv.total or 0)
        cost = float(d.freight_cost or 0)
        km = float(d.km or 0)
        region = (d.region or "A Classificar").strip() or "A Classificar"
        resp_name = (rsp.name if rsp else d.responsible) or "Não vinculado"
        resp_kind = (rsp.kind if rsp else d.responsible_type) or ""
        total["volumes"] += vol; total["value"] += value; total["cost"] += cost; total["km"] += km
        status[d.status] = status.get(d.status, 0) + 1
        rg = by_region.setdefault(region, {"name": region, "nfs": 0, "volumes": 0.0, "value": 0.0, "delivered": 0, "occurrences": 0, "responsibles": set()})
        rg["nfs"] += 1; rg["volumes"] += vol; rg["value"] += value; rg["responsibles"].add(resp_name)
        rg["delivered"] += int(d.status == "ENTREGUE"); rg["occurrences"] += int(d.status == "OCORRENCIA")
        rr = by_resp.setdefault(resp_name, {"name": resp_name, "kind": resp_kind, "nfs": 0, "volumes": 0.0, "value": 0.0, "cost": 0.0, "km": 0.0, "delivered": 0, "occurrences": 0, "regions": set()})
        rr["nfs"] += 1; rr["volumes"] += vol; rr["value"] += value; rr["cost"] += cost; rr["km"] += km
        rr["delivered"] += int(d.status == "ENTREGUE"); rr["occurrences"] += int(d.status == "OCORRENCIA"); rr["regions"].add(region)
        matrix.setdefault(region, {})[resp_name] = matrix.setdefault(region, {}).get(resp_name, 0) + 1
    for g in by_region.values():
        g["responsible_count"] = len(g.pop("responsibles"))
    for g in by_resp.values():
        g["region_count"] = len(g.pop("regions"))
        g["cost_per_delivery"] = g["cost"] / g["nfs"] if g["nfs"] else 0
        g["freight_pct"] = (g["cost"] / g["value"] * 100) if g["value"] and g["cost"] else 0
    cost_revenue_base = sum(g["value"] for g in by_resp.values() if g["cost"] > 0)
    total["freight_revenue_base"] = cost_revenue_base
    total["freight_pct"] = (total["cost"] / cost_revenue_base * 100) if cost_revenue_base else 0
    total["delivered_pct"] = (status.get("ENTREGUE", 0) / total["nfs"] * 100) if total["nfs"] else 0
    return total, status, by_region, by_resp, matrix


@app.get("/painel-entregas", response_class=HTMLResponse)
def painel_entregas(request: Request, status_filter: str = "", responsible_id: int = 0, q: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = _delivery_rows(db, cid, status=status_filter, responsible_id=responsible_id, q=q, limit=5000)
        all_rows = _delivery_rows(db, cid, limit=5000)
        responsibles, _regions, _boxes = _active_logistic_catalogs(db, cid)
        total, statuses, _by_region, by_resp, _matrix = _dashboard_aggregates(all_rows)
    return render(request, "painel_entregas.html", company=company, rows=rows, responsibles=responsibles,
                  status_filter=status_filter, responsible_id=responsible_id, q=q, total=total, statuses=statuses, by_resp=by_resp)


@app.get("/painel-gerencial", response_class=HTMLResponse)
def painel_gerencial(request: Request, detail_region: str = "", detail_responsible_id: int = 0):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = _delivery_rows(db, cid, limit=10000)
        total, statuses, by_region, by_resp, matrix = _dashboard_aggregates(rows)
        detail_rows = []
        detail_title = ""
        if detail_region:
            detail_rows = [r for r in rows if (r[0].region or "A Classificar") == detail_region]
            detail_title = f"Região: {detail_region}"
        elif detail_responsible_id:
            detail_rows = [r for r in rows if r[4] and r[4].id == detail_responsible_id]
            resp = next((r[4] for r in rows if r[4] and r[4].id == detail_responsible_id), None)
            detail_title = f"Responsável: {resp.name if resp else detail_responsible_id}"
        resp_ids = {r[4].name: r[4].id for r in rows if r[4]}
        detail_total = _dashboard_aggregates(detail_rows)[0] if detail_rows else None
    return render(request, "painel_gerencial.html", company=company, total=total, statuses=statuses,
                  by_region=by_region, by_resp=by_resp, matrix=matrix, detail_rows=detail_rows,
                  detail_title=detail_title, detail_total=detail_total, resp_ids=resp_ids)


def _report_rows(db, cid: int, *, date_from: str = "", date_to: str = "", region: str = "", responsible_id: int = 0,
                 status_filter: str = "", responsible_kind: str = ""):
    stmt = (select(Delivery, SalesInvoice, Partner, DeliveryAssignment, Responsible)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .outerjoin(DeliveryAssignment, DeliveryAssignment.delivery_id == Delivery.id)
            .outerjoin(Responsible, DeliveryAssignment.responsible_id == Responsible.id)
            .where(Delivery.company_id == cid))
    if date_from:
        stmt = stmt.where(SalesInvoice.forecast_date >= date_from)
    if date_to:
        stmt = stmt.where(SalesInvoice.forecast_date <= date_to)
    if region:
        stmt = stmt.where(Delivery.region == region)
    if responsible_id:
        stmt = stmt.where(DeliveryAssignment.responsible_id == responsible_id)
    if status_filter:
        stmt = stmt.where(Delivery.status == status_filter)
    if responsible_kind:
        stmt = stmt.where(Responsible.kind == responsible_kind)
    return db.execute(stmt.order_by(SalesInvoice.forecast_date, Delivery.region, Responsible.name, SalesInvoice.number).limit(50000)).all()


def _report_context(db, cid: int, date_from: str = "", date_to: str = "", region: str = "", responsible_id: int = 0,
                    status_filter: str = "", responsible_kind: str = ""):
    rows = _report_rows(db, cid, date_from=date_from, date_to=date_to, region=region, responsible_id=responsible_id,
                        status_filter=status_filter, responsible_kind=responsible_kind)
    total, statuses, by_region, by_resp, matrix = _dashboard_aggregates(rows)
    third_party = {k: v for k, v in by_resp.items() if v["kind"] in {"Motorista Externo", "Transportadora"}}
    return rows, total, statuses, by_region, by_resp, matrix, third_party


@app.get("/relatorios-gerenciais", response_class=HTMLResponse)
def relatorios_gerenciais(request: Request, date_from: str = "", date_to: str = "", region: str = "", responsible_id: int = 0,
                          status_filter: str = "", responsible_kind: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows, total, statuses, by_region, by_resp, matrix, third_party = _report_context(
            db, cid, date_from, date_to, region, responsible_id, status_filter, responsible_kind)
        responsibles, regions, _boxes = _active_logistic_catalogs(db, cid)
    return render(request, "relatorios_gerenciais.html", company=company, rows=rows, total=total, statuses=statuses,
                  by_region=by_region, by_resp=by_resp, matrix=matrix, third_party=third_party,
                  responsibles=responsibles, regions=regions, date_from=date_from, date_to=date_to, region=region,
                  responsible_id=responsible_id, status_filter=status_filter, responsible_kind=responsible_kind)


@app.get("/relatorios-gerenciais/imprimir", response_class=HTMLResponse)
def relatorios_gerenciais_imprimir(request: Request, date_from: str = "", date_to: str = "", region: str = "", responsible_id: int = 0,
                                   status_filter: str = "", responsible_kind: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows, total, statuses, by_region, by_resp, matrix, third_party = _report_context(
            db, cid, date_from, date_to, region, responsible_id, status_filter, responsible_kind)
    return render(request, "relatorios_gerenciais_impressao.html", company=company, rows=rows, total=total, statuses=statuses,
                  by_region=by_region, by_resp=by_resp, third_party=third_party, date_from=date_from, date_to=date_to,
                  region=region, status_filter=status_filter, responsible_kind=responsible_kind)


def _xlsx_sheet(wb, title: str, headers: list[str], rows: list[list]):
    ws = wb.create_sheet(title[:31])
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")
    for row in rows:
        ws.append(row)
    for col in range(1, len(headers) + 1):
        max_len = max([len(str(ws.cell(r, col).value or "")) for r in range(1, min(ws.max_row, 500) + 1)] + [8])
        ws.column_dimensions[get_column_letter(col)].width = min(max_len + 2, 45)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


@app.get("/relatorios-gerenciais/excel")
def relatorios_gerenciais_excel(request: Request, date_from: str = "", date_to: str = "", region: str = "", responsible_id: int = 0,
                                status_filter: str = "", responsible_kind: str = ""):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        rows, total, statuses, by_region, by_resp, matrix, third_party = _report_context(
            db, cid, date_from, date_to, region, responsible_id, status_filter, responsible_kind)
    wb = Workbook(); wb.remove(wb.active)
    _xlsx_sheet(wb, "Resumo", ["Indicador", "Valor"], [
        ["NFs / entregas", total["nfs"]], ["Volumes", total["volumes"]], ["Valor transportado", total["value"]],
        ["Custo de frete", total["cost"]], ["Faturamento com custo informado", total["freight_revenue_base"]],
        ["Frete / faturamento com custo (%)", total["freight_pct"]], ["KM", total["km"]], ["% entregues", total["delivered_pct"]],
    ])
    _xlsx_sheet(wb, "Por Motorista", ["Responsável", "Tipo", "NFs", "Volumes", "Valor", "Custo", "Frete/Faturamento %", "KM", "Entregues", "Ocorrências"], [
        [g["name"], g["kind"], g["nfs"], g["volumes"], g["value"], g["cost"], g["freight_pct"], g["km"], g["delivered"], g["occurrences"]]
        for g in sorted(by_resp.values(), key=lambda x: x["name"])
    ])
    _xlsx_sheet(wb, "Por Região", ["Região", "NFs", "Volumes", "Valor", "Responsáveis", "Entregues", "Ocorrências"], [
        [g["name"], g["nfs"], g["volumes"], g["value"], g["responsible_count"], g["delivered"], g["occurrences"]]
        for g in sorted(by_region.values(), key=lambda x: x["name"])
    ])
    resp_names = sorted(by_resp)
    _xlsx_sheet(wb, "Motorista x Região", ["Região", *resp_names, "Total"], [
        [rg, *[matrix.get(rg, {}).get(rn, 0) for rn in resp_names], sum(matrix.get(rg, {}).values())]
        for rg in sorted(matrix)
    ])
    _xlsx_sheet(wb, "Terceirizados", ["Responsável", "Tipo", "NFs", "Volumes", "Valor", "Custo", "Frete/Faturamento %", "KM"], [
        [g["name"], g["kind"], g["nfs"], g["volumes"], g["value"], g["cost"], g["freight_pct"], g["km"]]
        for g in sorted(third_party.values(), key=lambda x: x["name"])
    ])
    _xlsx_sheet(wb, "NFs Detalhadas", ["Previsão/Entrega", "NF", "Cliente", "Região", "Responsável", "Tipo", "Volumes", "Caixa", "Valor", "Status", "Transportadora 1", "Transportadora 2", "KM", "Custo"], [
        [inv.forecast_date or "", inv.number or "", cliente_exibicao(p.name if p else "", p.trade_name if p else ""), d.region or "A Classificar",
         rsp.name if rsp else (d.responsible or "Não vinculado"), rsp.kind if rsp else (d.responsible_type or ""), d.volumes or inv.volumes or 0,
         d.box_type or "", inv.total or 0, d.status, inv.carrier or "", inv.carrier2 or "", d.km or 0, d.freight_cost or 0]
        for d, inv, p, a, rsp in rows
    ])
    out = io.BytesIO(); wb.save(out)
    filename = f"relatorios_gerenciais_{date.today().isoformat()}.xlsx"
    return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/roteiros/{route_id}/imprimir", response_class=HTMLResponse)
def imprimir_roteiro(request: Request, route_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return HTMLResponse("Roteiro não encontrado", status_code=404)
        resp = db.get(Responsible, route.responsible_id)
        rows = db.execute(select(RouteStop, Delivery, SalesInvoice, Partner)
                          .join(Delivery, RouteStop.delivery_id == Delivery.id)
                          .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                          .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                          .where(RouteStop.route_id == route.id).order_by(RouteStop.stop_order)).all()
        total_value = sum(inv.total or 0 for _stop, _d, inv, _p in rows)
        total_volumes = sum(d.volumes or inv.volumes or 0 for _stop, d, inv, _p in rows)
    return render(request, "roteiro_impressao.html", company=company, route=route, responsible=resp, rows=rows,
                  total_value=total_value, total_volumes=total_volumes)


@app.post("/roteiros/{route_id}/ordem")
def salvar_ordem_roteiro(request: Request, route_id: int, stop_ids: list[int] = Form([]), stop_orders: list[int] = Form([])):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid or route.status != "PLANEJADO":
            return JSONResponse({"error": "roteiro inválido para edição"}, status_code=400)
        for sid, order in zip(stop_ids, stop_orders):
            stop = db.get(RouteStop, sid)
            if stop and stop.route_id == route.id:
                stop.stop_order = max(1, int(order or 1))
        db.commit()
    return RedirectResponse(f"/roteiros/{route_id}", status_code=303)


@app.get("/responsaveis", response_class=HTMLResponse)
def responsaveis(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = db.scalars(select(Responsible).where(Responsible.company_id == cid).order_by(Responsible.active.desc(), Responsible.name)).all()
        users = db.scalars(select(AppUser).join(UserCompanyAccess, UserCompanyAccess.user_id == AppUser.id).where(AppUser.active.is_(True), UserCompanyAccess.company_id == cid, UserCompanyAccess.active.is_(True)).distinct().order_by(AppUser.name, AppUser.username)).all()
        links = db.execute(select(DriverUserLink, AppUser).join(AppUser, DriverUserLink.user_id == AppUser.id).where(DriverUserLink.company_id == cid, DriverUserLink.active.is_(True))).all()
        linked_user_by_resp = {link.responsible_id: user for link, user in links}
        doc_status = {r.id: _driver_document_status(db, cid, r.id) for r in rows if r.kind in {"Motorista Interno", "Motorista Externo"}}
        vehicle_by_resp = {v.responsible_id: v for v in db.scalars(select(Vehicle).where(Vehicle.company_id == cid, Vehicle.active.is_(True), Vehicle.responsible_id.is_not(None))).all()}
        location_by_resp = {}
        for r in rows:
            loc = db.scalar(select(DriverLocation).where(DriverLocation.company_id == cid, DriverLocation.responsible_id == r.id).order_by(DriverLocation.received_at.desc()).limit(1))
            if loc: location_by_resp[r.id] = loc
    return render(request, "responsaveis.html", company=company, rows=rows, users=users, linked_user_by_resp=linked_user_by_resp, doc_status=doc_status, vehicle_by_resp=vehicle_by_resp, location_by_resp=location_by_resp)


@app.post("/responsaveis")
def criar_responsavel(request: Request, name: str = Form(...), kind: str = Form("Motorista Interno"),
                      default_freight_type: str = Form("Valor fechado"), default_freight_value: float = Form(0),
                      default_freight_percent: str = Form(""), notes: str = Form("")):
    allowed = {"Motorista Interno", "Motorista Externo", "Transportadora", "COLETA"}
    try:
        default_percent_value = float(str(default_freight_percent).replace(",", ".")) if str(default_freight_percent).strip() else None
    except Exception:
        default_percent_value = None
    if kind not in allowed or not name.strip():
        return JSONResponse({"error": "dados inválidos"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        exists = db.scalar(select(Responsible).where(Responsible.company_id == cid, func.lower(Responsible.name) == name.strip().lower(), Responsible.kind == kind).limit(1))
        if not exists:
            db.add(Responsible(company_id=cid, name=name.strip(), kind=kind,
                               default_freight_type=default_freight_type, default_freight_value=max(0, default_freight_value or 0),
                               default_freight_percent=default_percent_value, notes=notes.strip() or None))
            db.commit()
    return RedirectResponse("/responsaveis", status_code=303)


@app.post("/responsaveis/{responsible_id}/toggle")
def toggle_responsavel(request: Request, responsible_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.get(Responsible, responsible_id)
        if not row or row.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        row.active = not row.active
        db.commit()
    return RedirectResponse("/responsaveis", status_code=303)


@app.get("/parametros-logistica", response_class=HTMLResponse)
def parametros_logistica(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        regions = db.scalars(select(Region).where(Region.company_id == cid).order_by(Region.sort_order, Region.name)).all()
        boxes = db.scalars(select(BoxType).where(BoxType.company_id == cid).order_by(BoxType.sort_order, BoxType.name)).all()
    return render(request, "parametros_logistica.html", company=company, regions=regions, boxes=boxes)


@app.post("/parametros-logistica/regiao")
def criar_regiao(request: Request, name: str = Form(...)):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        clean = name.strip()
        if clean and not db.scalar(select(Region).where(Region.company_id == cid, func.lower(Region.name) == clean.lower()).limit(1)):
            db.add(Region(company_id=cid, name=clean, sort_order=100))
            db.commit()
    return RedirectResponse("/parametros-logistica", status_code=303)


@app.post("/parametros-logistica/caixa")
def criar_caixa(request: Request, name: str = Form(...)):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        clean = name.strip()
        if clean and not db.scalar(select(BoxType).where(BoxType.company_id == cid, func.lower(BoxType.name) == clean.lower()).limit(1)):
            db.add(BoxType(company_id=cid, name=clean, sort_order=100))
            db.commit()
    return RedirectResponse("/parametros-logistica", status_code=303)


@app.post("/parametros-logistica/{kind}/{item_id}/toggle")
def toggle_parametro_logistica(request: Request, kind: str, item_id: int):
    cls = Region if kind == "regiao" else BoxType if kind == "caixa" else None
    if not cls:
        return JSONResponse({"error": "tipo inválido"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.get(cls, item_id)
        if not row or row.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        row.active = not row.active
        db.commit()
    return RedirectResponse("/parametros-logistica", status_code=303)


@app.get("/regras-entrega", response_class=HTMLResponse)
def regras_entrega(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = db.execute(select(DeliveryRule, Responsible).outerjoin(Responsible, DeliveryRule.responsible_id == Responsible.id)
                          .where(DeliveryRule.company_id == cid).order_by(DeliveryRule.id.desc())).all()
        responsibles, regions, boxes = _active_logistic_catalogs(db, cid)
    return render(request, "regras_entrega.html", company=company, rows=rows, responsibles=responsibles, regions=regions, boxes=boxes)


@app.post("/regras-entrega")
def criar_regra_entrega(request: Request, customer_cnpj: str = Form(""), customer_name: str = Form(""), region: str = Form(""),
                        responsible_id: int = Form(0), box_type: str = Form(""), priority: str = Form("Normal"),
                        window_start: str = Form(""), window_end: str = Form(""), window_mandatory: str = Form("0"),
                        stop_minutes: int = Form(10), mon: str = Form("0"), tue: str = Form("0"), wed: str = Form("0"),
                        thu: str = Form("0"), fri: str = Form("0"), sat: str = Form("0"), sun: str = Form("0"), notes: str = Form("")):
    cnpj = "".join(ch for ch in customer_cnpj if ch.isdigit()) or None
    name = customer_name.strip() or None
    if not cnpj and not name:
        return JSONResponse({"error": "informe CNPJ ou cliente"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        rule = None
        if cnpj:
            rule = db.scalar(select(DeliveryRule).where(DeliveryRule.company_id == cid, DeliveryRule.customer_cnpj == cnpj).limit(1))
        if not rule and name:
            rule = db.scalar(select(DeliveryRule).where(DeliveryRule.company_id == cid, DeliveryRule.customer_name == name).limit(1))
        if not rule:
            rule = DeliveryRule(company_id=cid, customer_cnpj=cnpj, customer_name=name)
            db.add(rule)
        rule.customer_cnpj, rule.customer_name = cnpj, name
        rule.region = region.strip() or None
        rule.responsible_id = responsible_id or None
        rule.box_type = box_type.strip() or None
        rule.priority = priority.strip() or "Normal"
        rule.window_start = window_start.strip() or None
        rule.window_end = window_end.strip() or None
        rule.window_mandatory = window_mandatory == "1"
        rule.stop_minutes = max(0, stop_minutes or 0)
        rule.mon, rule.tue, rule.wed, rule.thu, rule.fri, rule.sat, rule.sun = [x == "1" for x in (mon, tue, wed, thu, fri, sat, sun)]
        if not any((rule.mon, rule.tue, rule.wed, rule.thu, rule.fri, rule.sat, rule.sun)):
            rule.mon = rule.tue = rule.wed = rule.thu = rule.fri = True
        rule.notes = notes.strip() or None
        rule.active = True
        db.commit()
    return RedirectResponse("/regras-entrega", status_code=303)


@app.post("/regras-entrega/{rule_id}/toggle")
def toggle_regra_entrega(request: Request, rule_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        row = db.get(DeliveryRule, rule_id)
        if not row or row.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        row.active = not row.active
        db.commit()
    return RedirectResponse("/regras-entrega", status_code=303)


@app.get("/roteiros", response_class=HTMLResponse)
def roteiros(request: Request, responsible_id: int = 0, msg: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        responsibles = db.scalars(select(Responsible).where(
            Responsible.company_id == cid, Responsible.active.is_(True)
        ).order_by(Responsible.name)).all()
        pending_counts = dict(db.execute(select(Responsible.id, func.count(Delivery.id))
            .join(DeliveryAssignment, DeliveryAssignment.responsible_id == Responsible.id)
            .join(Delivery, Delivery.id == DeliveryAssignment.delivery_id)
            .where(Responsible.company_id == cid, Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]))
            .group_by(Responsible.id)).all())

        stmt = (select(Route, Responsible, RouteStop, Delivery, SalesInvoice, Partner)
            .join(Responsible, Route.responsible_id == Responsible.id)
            .join(RouteStop, RouteStop.route_id == Route.id)
            .join(Delivery, RouteStop.delivery_id == Delivery.id)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"])))
        if responsible_id:
            stmt = stmt.where(Route.responsible_id == responsible_id)
        active_rows = db.execute(stmt.order_by(Responsible.name, Route.route_date.desc(), Route.id.desc(), RouteStop.stop_order)).all()

        # Cards consideram todos os roteiros ativos, mesmo quando a tela está filtrada.
        card_counts = dict(db.execute(
            select(Route.responsible_id, func.count(RouteStop.id))
            .join(RouteStop, RouteStop.route_id == Route.id)
            .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"]))
            .group_by(Route.responsible_id)
        ).all())
        driver_cards = [r for r in responsibles if card_counts.get(r.id, 0) > 0]

        groups_map: dict[int, dict] = {}
        for route, resp, stop, delivery, invoice, partner in active_rows:
            group = groups_map.setdefault(resp.id, {
                "responsible": resp, "routes": {}, "delivery_count": 0,
                "total_volumes": 0.0, "total_value": 0.0,
            })
            route_data = group["routes"].setdefault(route.id, {"route": route, "rows": []})
            route_data["rows"].append((stop, delivery, invoice, partner))
            group["delivery_count"] += 1
            group["total_volumes"] += (delivery.volumes or invoice.volumes or 0)
            group["total_value"] += (invoice.total or 0)
        route_groups = []
        for group in groups_map.values():
            group["routes"] = list(group["routes"].values())
            route_groups.append(group)

        finalized_route_rows = db.execute(
            select(Route, Responsible, func.count(RouteStop.id))
            .join(Responsible, Route.responsible_id == Responsible.id)
            .outerjoin(RouteStop, RouteStop.route_id == Route.id)
            .where(Route.company_id == cid, Route.status == "FINALIZADO")
            .group_by(Route.id, Responsible.id)
            .order_by(Route.id.desc()).limit(40)
        ).all()
    return render(
        request, "roteiros.html", company=company, responsibles=responsibles, pending_counts=pending_counts,
        driver_cards=driver_cards, card_counts=card_counts, route_groups=route_groups,
        finalized_route_rows=finalized_route_rows, responsible_id=responsible_id, msg=msg,
        today=date.today().isoformat()
    )


@app.post("/roteiros/trocar-motorista-lote")
def trocar_motorista_lote(
    request: Request, delivery_ids: list[int] = Form([]), responsible_id: int = Form(0),
    return_responsible_id: int = Form(0)
):
    return_base = f"/roteiros?responsible_id={return_responsible_id}" if return_responsible_id else "/roteiros"
    if not delivery_ids:
        sep = "&" if "?" in return_base else "?"
        return RedirectResponse(f"{return_base}{sep}msg=selecione", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        target_resp = db.get(Responsible, responsible_id) if responsible_id else None
        if not target_resp or target_resp.company_id != cid or not target_resp.active:
            sep = "&" if "?" in return_base else "?"
            return RedirectResponse(f"{return_base}{sep}msg=selecione-motorista", status_code=303)
        if target_resp.kind in {"Motorista Interno", "Motorista Externo"} and _driver_document_status(db, cid, target_resp.id).get("block"):
            sep = "&" if "?" in return_base else "?"
            return RedirectResponse(f"{return_base}{sep}msg=documento-vencido", status_code=303)

        rows = db.execute(
            select(RouteStop, Route, Delivery)
            .join(Route, RouteStop.route_id == Route.id)
            .join(Delivery, RouteStop.delivery_id == Delivery.id)
            .where(
                Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"]),
                Delivery.id.in_(delivery_ids),
            )
            .order_by(Route.id, RouteStop.stop_order)
        ).all()
        if not rows:
            sep = "&" if "?" in return_base else "?"
            return RedirectResponse(f"{return_base}{sep}msg=selecione", status_code=303)

        target_cache: dict[tuple[str, str], Route] = {}
        next_order_cache: dict[int, int] = {}
        touched_sources: dict[int, Route] = {}
        moved = 0
        for stop, source, delivery in rows:
            if source.responsible_id == target_resp.id:
                _assign_delivery(db, cid, delivery, target_resp.id)
                continue
            key = (source.route_date, source.status)
            target = target_cache.get(key)
            if not target:
                target = db.scalar(select(Route).where(
                    Route.company_id == cid, Route.responsible_id == target_resp.id,
                    Route.route_date == source.route_date, Route.status == source.status
                ).order_by(Route.id.desc()).limit(1))
                if not target:
                    target = Route(
                        company_id=cid, responsible_id=target_resp.id, route_date=source.route_date,
                        status=source.status,
                        started_at=(source.started_at or datetime.utcnow()) if source.status == "EM ROTA" else None,
                    )
                    db.add(target); db.flush()
                    db.add(RouteCost(
                        company_id=cid, route_id=target.id, charge_type=target_resp.default_freight_type,
                        freight_value=target_resp.default_freight_value or 0,
                        freight_percent=target_resp.default_freight_percent,
                    ))
                target_cache[key] = target
                next_order_cache[target.id] = (db.scalar(select(func.max(RouteStop.stop_order)).where(RouteStop.route_id == target.id)) or 0) + 1
            next_order = next_order_cache[target.id]
            touched_sources[source.id] = source
            db.delete(stop)
            db.flush()
            db.add(RouteStop(route_id=target.id, delivery_id=delivery.id, stop_order=next_order))
            next_order_cache[target.id] = next_order + 1
            _assign_delivery(db, cid, delivery, target_resp.id)
            db.add(DeliveryMovement(
                company_id=cid, delivery_id=delivery.id, movement_type="TROCA_MOTORISTA",
                old_status=delivery.status, new_status=delivery.status,
                note=f"Roteiro #{source.id} → #{target.id}; novo responsável: {target_resp.name}",
            ))
            moved += 1

        for source in touched_sources.values():
            _renumber_route(db, source.id)
            remaining = db.scalar(select(func.count(RouteStop.id)).where(RouteStop.route_id == source.id)) or 0
            if remaining == 0:
                if source.status == "PLANEJADO":
                    source_cost = db.scalar(select(RouteCost).where(RouteCost.route_id == source.id).limit(1))
                    if source_cost:
                        db.delete(source_cost)
                    db.delete(source)
                elif source.status == "EM ROTA":
                    source.status = "FINALIZADO"
                    source.finished_at = datetime.utcnow()
        db.commit()
    sep = "&" if "?" in return_base else "?"
    return RedirectResponse(f"{return_base}{sep}msg=motorista-{moved}", status_code=303)


@app.post("/roteiros/criar")
def criar_roteiro(request: Request, responsible_id: int = Form(...), route_date: str = Form(...)):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        resp = db.get(Responsible, responsible_id)
        if not resp or resp.company_id != cid or not resp.active:
            return JSONResponse({"error": "responsável inválido"}, status_code=400)
        active_route_deliveries = (select(RouteStop.delivery_id)
            .join(Route, RouteStop.route_id == Route.id)
            .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"])))
        deliveries = db.scalars(select(Delivery)
            .join(DeliveryAssignment, DeliveryAssignment.delivery_id == Delivery.id)
            .where(Delivery.company_id == cid, DeliveryAssignment.responsible_id == responsible_id,
                   Delivery.status.in_(["PENDENTE", "REPROGRAMADA"]),
                   ~Delivery.id.in_(active_route_deliveries))
            .order_by(Delivery.region, Delivery.id)).all()
        if not deliveries:
            return RedirectResponse("/roteiros?msg=sem_entregas", status_code=303)
        route = db.scalar(select(Route).where(
            Route.company_id == cid, Route.responsible_id == responsible_id,
            Route.route_date == route_date, Route.status == "PLANEJADO"
        ).order_by(Route.id.desc()).limit(1))
        if not route:
            route = Route(company_id=cid, responsible_id=responsible_id, route_date=route_date, status="PLANEJADO")
            db.add(route); db.flush()
            db.add(RouteCost(company_id=cid, route_id=route.id, charge_type=resp.default_freight_type,
                             freight_value=resp.default_freight_value or 0, freight_percent=resp.default_freight_percent))
        next_order = (db.scalar(select(func.max(RouteStop.stop_order)).where(RouteStop.route_id == route.id)) or 0) + 1
        for offset, delivery in enumerate(deliveries):
            order = next_order + offset
            db.add(RouteStop(route_id=route.id, delivery_id=delivery.id, stop_order=order))
            db.add(DeliveryMovement(company_id=cid, delivery_id=delivery.id, movement_type="ROTEIRIZADA",
                                    old_status=delivery.status, new_status=delivery.status,
                                    note=f"Roteiro #{route.id} - ordem {order}"))
        db.commit()
    return RedirectResponse(f"/roteiros/{route.id}", status_code=303)


@app.get("/roteiros/{route_id}", response_class=HTMLResponse)
def roteiro_detalhe(request: Request, route_id: int):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return HTMLResponse("Roteiro não encontrado", status_code=404)
        resp = db.get(Responsible, route.responsible_id)
        rows = db.execute(select(RouteStop, Delivery, SalesInvoice, Partner)
            .join(Delivery, RouteStop.delivery_id == Delivery.id)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .where(RouteStop.route_id == route.id).order_by(RouteStop.stop_order)).all()
        cost = db.scalar(select(RouteCost).where(RouteCost.route_id == route.id).limit(1))
        total_value = sum((inv.total or 0) for _, _, inv, _ in rows)
        total_volumes = sum((d.volumes or inv.volumes or 0) for _, d, inv, _ in rows)
        responsibles = db.scalars(select(Responsible).where(Responsible.company_id == cid, Responsible.active.is_(True)).order_by(Responsible.name)).all()
        driver_email = ""
        if resp:
            link = db.scalar(select(DriverUserLink).where(
                DriverUserLink.company_id == cid, DriverUserLink.responsible_id == resp.id, DriverUserLink.active.is_(True)
            ).order_by(DriverUserLink.id.desc()).limit(1))
            if link:
                linked_user = db.get(AppUser, link.user_id)
                driver_email = (linked_user.email or "").strip() if linked_user else ""
        smtp = get_smtp_settings(db, cid)
    return render(request, "roteiro_detalhe.html", company=company, route=route, responsible=resp, rows=rows,
                  cost=cost, total_value=total_value, total_volumes=total_volumes, responsibles=responsibles,
                  driver_email=driver_email, smtp=smtp)


@app.post("/roteiros/{route_id}/enviar-email")
def enviar_roteiro_email(request: Request, route_id: int, recipient: str = Form(...)):
    recipient = (recipient or "").strip()
    if not recipient or "@" not in recipient:
        return RedirectResponse(f"/roteiros/{route_id}?msg=email-invalido", status_code=303)
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return HTMLResponse("Roteiro não encontrado", status_code=404)
        smtp = get_smtp_settings(db, cid)
        if not smtp.get("active") or not smtp.get("host") or not smtp.get("from_email"):
            return RedirectResponse(f"/roteiros/{route_id}?msg=smtp-inativo", status_code=303)
        resp = db.get(Responsible, route.responsible_id)
        rows = db.execute(select(RouteStop, Delivery, SalesInvoice, Partner)
            .join(Delivery, RouteStop.delivery_id == Delivery.id)
            .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
            .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
            .where(RouteStop.route_id == route.id).order_by(RouteStop.stop_order)).all()
        subject = f"Roteiro #{route.id} - {route.route_date}"
        lines = [
            f"Roteiro #{route.id}",
            f"Data: {route.route_date}",
            f"Responsável: {resp.name if resp else 'Não informado'}",
            f"Paradas: {len(rows)}",
            "",
        ]
        html_rows = []
        for stop, delivery, inv, partner in rows:
            eff = endereco_entrega_efetivo(inv, partner)
            client = cliente_exibicao(partner.name if partner else "", partner.trade_name if partner else "") or "Cliente não identificado"
            address = eff.get("address") or eff.get("query") or "—"
            district = eff.get("district") or ""
            city = eff.get("city") or ""
            complement = " · ".join(x for x in (district, city) if x)
            lines.append(f"{stop.stop_order}. NF-e {inv.number or '—'} - {client} - {address}{(' - ' + complement) if complement else ''}")
            html_rows.append(
                "<tr>"
                f"<td>{stop.stop_order}</td><td>{html.escape(str(inv.number or '—'))}</td>"
                f"<td>{html.escape(client)}</td><td>{html.escape(address)}</td>"
                f"<td>{html.escape(delivery.region or 'A Classificar')}</td>"
                "</tr>"
            )
        body = "\n".join(lines)
        html_body = (
            f"<h2>Roteiro #{route.id}</h2><p><b>Data:</b> {html.escape(str(route.route_date))}<br>"
            f"<b>Responsável:</b> {html.escape(resp.name if resp else 'Não informado')}<br>"
            f"<b>Paradas:</b> {len(rows)}</p>"
            "<table style='border-collapse:collapse;width:100%'><thead><tr>"
            "<th style='text-align:left'>Ordem</th><th style='text-align:left'>NF-e</th><th style='text-align:left'>Cliente</th>"
            "<th style='text-align:left'>Endereço</th><th style='text-align:left'>Região</th></tr></thead><tbody>"
            + "".join(html_rows) + "</tbody></table>"
        )
        try:
            _smtp_send_notice(smtp, recipient, subject, body, html_body)
            ac = access_context(db, request)
            add_audit(db, ac, "ROTEIRO_EMAIL", "route", route.id, f"Roteiro enviado para {recipient}")
            db.commit()
            return RedirectResponse(f"/roteiros/{route_id}?msg=email-enviado", status_code=303)
        except Exception as exc:
            ac = access_context(db, request)
            add_audit(db, ac, "ROTEIRO_EMAIL_ERRO", "route", route.id, str(exc)[:500])
            db.commit()
            return RedirectResponse(f"/roteiros/{route_id}?msg=email-erro", status_code=303)


@app.post("/roteiros/{route_id}/trocar-motorista")
def trocar_motorista_roteiro(request: Request, route_id: int, delivery_ids: list[int] = Form([]), responsible_id: int = Form(0)):
    if not delivery_ids:
        return RedirectResponse(f"/roteiros/{route_id}?msg=selecione", status_code=303)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        source = db.get(Route, route_id)
        if not source or source.company_id != cid:
            return JSONResponse({"error": "roteiro não encontrado"}, status_code=404)
        if source.status == "FINALIZADO":
            return RedirectResponse(f"/roteiros/{route_id}?msg=finalizado", status_code=303)
        target_resp = db.get(Responsible, responsible_id) if responsible_id else None
        if not target_resp or target_resp.company_id != cid or not target_resp.active:
            return RedirectResponse(f"/roteiros/{route_id}?msg=selecione-motorista", status_code=303)
        if target_resp.kind in {"Motorista Interno", "Motorista Externo"} and _driver_document_status(db, cid, target_resp.id).get("block"):
            return RedirectResponse(f"/roteiros/{route_id}?msg=documento-vencido", status_code=303)

        valid_stops = db.scalars(
            select(RouteStop).where(RouteStop.route_id == route_id, RouteStop.delivery_id.in_(delivery_ids)).order_by(RouteStop.stop_order)
        ).all()
        if not valid_stops:
            return RedirectResponse(f"/roteiros/{route_id}?msg=selecione", status_code=303)

        # Se o motorista escolhido é o atual, apenas garante o vínculo individual.
        if target_resp.id == source.responsible_id:
            for stop in valid_stops:
                delivery = db.get(Delivery, stop.delivery_id)
                if delivery:
                    _assign_delivery(db, cid, delivery, target_resp.id)
            db.commit()
            return RedirectResponse(f"/roteiros/{route_id}?msg=motorista-{len(valid_stops)}", status_code=303)

        target = db.scalar(
            select(Route).where(
                Route.company_id == cid,
                Route.responsible_id == target_resp.id,
                Route.route_date == source.route_date,
                Route.status == source.status,
            ).order_by(Route.id.desc()).limit(1)
        )
        if not target:
            target = Route(
                company_id=cid,
                responsible_id=target_resp.id,
                route_date=source.route_date,
                status=source.status,
                started_at=(source.started_at or datetime.utcnow()) if source.status == "EM ROTA" else None,
            )
            db.add(target); db.flush()
            db.add(RouteCost(
                company_id=cid, route_id=target.id,
                charge_type=target_resp.default_freight_type,
                freight_value=target_resp.default_freight_value or 0,
                freight_percent=target_resp.default_freight_percent,
            ))

        next_order = (db.scalar(select(func.max(RouteStop.stop_order)).where(RouteStop.route_id == target.id)) or 0) + 1
        moved = 0
        for stop in valid_stops:
            delivery = db.get(Delivery, stop.delivery_id)
            if not delivery:
                continue
            db.delete(stop)
            db.flush()
            db.add(RouteStop(route_id=target.id, delivery_id=delivery.id, stop_order=next_order))
            next_order += 1
            _assign_delivery(db, cid, delivery, target_resp.id)
            db.add(DeliveryMovement(
                company_id=cid, delivery_id=delivery.id, movement_type="TROCA_MOTORISTA",
                old_status=delivery.status, new_status=delivery.status,
                note=f"Roteiro #{source.id} → #{target.id}; novo responsável: {target_resp.name}",
            ))
            moved += 1

        _renumber_route(db, source.id)
        remaining = db.scalar(select(func.count(RouteStop.id)).where(RouteStop.route_id == source.id)) or 0
        source_removed = False
        if remaining == 0:
            if source.status == "PLANEJADO":
                source_cost = db.scalar(select(RouteCost).where(RouteCost.route_id == source.id).limit(1))
                if source_cost:
                    db.delete(source_cost)
                db.delete(source)
                source_removed = True
            elif source.status == "EM ROTA":
                source.status = "FINALIZADO"
                source.finished_at = datetime.utcnow()
        db.commit()
        redirect_id = target.id if source_removed else route_id
    return RedirectResponse(f"/roteiros/{redirect_id}?msg=motorista-{moved}", status_code=303)


@app.post("/roteiros/{route_id}/iniciar")
def iniciar_roteiro(request: Request, route_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        route.status = "EM ROTA"; route.started_at = datetime.utcnow()
        deliveries = db.scalars(select(Delivery).join(RouteStop, RouteStop.delivery_id == Delivery.id).where(RouteStop.route_id == route.id)).all()
        for delivery in deliveries:
            if delivery.status not in {"ENTREGUE", "NAO ENTREGUE"}:
                _set_delivery_status(db, cid, delivery, "EM ROTA", f"Roteiro #{route.id} iniciado", "INICIO_ROTA")
        db.commit()
    return RedirectResponse(f"/roteiros/{route_id}", status_code=303)


@app.post("/roteiros/{route_id}/finalizar")
def finalizar_roteiro(request: Request, route_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        route.status = "FINALIZADO"; route.finished_at = datetime.utcnow()
        db.commit()
    return RedirectResponse(f"/roteiros/{route_id}", status_code=303)


@app.get("/baixa-entregas", response_class=HTMLResponse)
def baixa_entregas(request: Request, status: str = "", msg: str = ""):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        active_route_rows = db.execute(
            select(RouteStop.delivery_id, Route)
            .join(Route, RouteStop.route_id == Route.id)
            .where(Route.company_id == cid, Route.status.in_(["PLANEJADO", "EM ROTA"]))
            .order_by(Route.id.desc())
        ).all()
        route_by_delivery = {}
        for delivery_id, route in active_route_rows:
            route_by_delivery.setdefault(delivery_id, route)
        base_rows = _delivery_rows(db, cid, status="", limit=2000)
        active_rows = [row for row in base_rows if row[0].id in route_by_delivery]
        status_counts = {}
        for row in active_rows:
            key = row[0].status or "PENDENTE"
            status_counts[key] = status_counts.get(key, 0) + 1
        rows = [row for row in active_rows if not status or row[0].status == status]
    return render(request, "baixa_entregas.html", company=company, rows=rows, status=status, msg=msg,
                  route_by_delivery=route_by_delivery, status_counts=status_counts, total_routed=len(active_rows))


@app.post("/baixa-entregas/lote")
def baixa_entregas_lote(request: Request, delivery_ids: list[int] = Form([]), action: str = Form(""), note: str = Form("")):
    if not delivery_ids:
        return RedirectResponse("/baixa-entregas?msg=selecione", status_code=303)
    status_map = {"ENTREGUE": "ENTREGUE", "REPROGRAMAR": "REPROGRAMADA"}
    new_status = status_map.get(action)
    if not new_status:
        return RedirectResponse("/baixa-entregas?msg=acao-invalida", status_code=303)
    changed = 0
    skipped = 0
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        deliveries = db.scalars(select(Delivery).where(Delivery.company_id == cid, Delivery.id.in_(delivery_ids))).all()
        for delivery in deliveries:
            if _apply_delivery_closeout(db, cid, delivery, new_status, note, "Ocorrência"):
                changed += 1
            else:
                skipped += 1
        db.commit()
    return RedirectResponse(f"/baixa-entregas?msg=lote-{changed}-{skipped}", status_code=303)


@app.post("/entregas/{delivery_id}/status")
def alterar_status_entrega(request: Request, delivery_id: int, new_status: str = Form(...), note: str = Form(""), occurrence_type: str = Form("Ocorrência")):
    allowed = {"ENTREGUE", "NAO ENTREGUE", "OCORRENCIA", "REPROGRAMADA"}
    if new_status not in allowed:
        return JSONResponse({"error": "status inválido"}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        delivery = db.get(Delivery, delivery_id)
        if not delivery or delivery.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        if not _apply_delivery_closeout(db, cid, delivery, new_status, note, occurrence_type):
            return RedirectResponse("/baixa-entregas?msg=nao-roteirizada", status_code=303)
        db.commit()
    return RedirectResponse("/baixa-entregas?msg=ok", status_code=303)

@app.get("/ocorrencias", response_class=HTMLResponse)
def ocorrencias(request: Request, resolved: str = "0"):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        stmt = (select(DeliveryOccurrence, Delivery, SalesInvoice, Partner, Responsible)
                .join(Delivery, DeliveryOccurrence.delivery_id == Delivery.id)
                .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                .outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                .outerjoin(Responsible, DeliveryOccurrence.responsible_id == Responsible.id)
                .where(DeliveryOccurrence.company_id == cid))
        if resolved != "all":
            stmt = stmt.where(DeliveryOccurrence.resolved.is_(resolved == "1"))
        rows = db.execute(stmt.order_by(DeliveryOccurrence.id.desc()).limit(500)).all()
    return render(request, "ocorrencias.html", company=company, rows=rows, resolved=resolved)


@app.post("/ocorrencias/{occurrence_id}/resolver")
def resolver_ocorrencia(request: Request, occurrence_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        occ = db.get(DeliveryOccurrence, occurrence_id)
        if not occ or occ.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        occ.resolved = True; occ.resolved_at = datetime.utcnow()
        db.commit()
    return RedirectResponse("/ocorrencias", status_code=303)


@app.get("/custos-roteiro", response_class=HTMLResponse)
def custos_roteiro(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        rows = db.execute(select(Route, Responsible, RouteCost)
            .join(Responsible, Route.responsible_id == Responsible.id)
            .outerjoin(RouteCost, RouteCost.route_id == Route.id)
            .where(Route.company_id == cid).order_by(Route.id.desc()).limit(200)).all()
    return render(request, "custos_roteiro.html", company=company, rows=rows)


@app.post("/custos-roteiro/{route_id}")
def salvar_custo_roteiro(request: Request, route_id: int, charge_type: str = Form("Valor fechado"), freight_value: float = Form(0),
                         freight_percent: str = Form(""), km_initial: str = Form(""),
                         km_final: str = Form(""), notes: str = Form("")):
    def _opt_float(value):
        txt = str(value or "").strip().replace(",", ".")
        if not txt:
            return None
        try:
            return float(txt)
        except Exception:
            return None
    freight_percent_value = _opt_float(freight_percent)
    km_initial_value = _opt_float(km_initial)
    km_final_value = _opt_float(km_final)

    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        route = db.get(Route, route_id)
        if not route or route.company_id != cid:
            return JSONResponse({"error": "não encontrado"}, status_code=404)
        cost = db.scalar(select(RouteCost).where(RouteCost.route_id == route.id).limit(1))
        if not cost:
            cost = RouteCost(company_id=cid, route_id=route.id)
            db.add(cost)
        cost.charge_type = charge_type
        cost.freight_percent = freight_percent_value
        cost.km_initial = km_initial_value
        cost.km_final = km_final_value
        cost.km_realized = max(0, (km_final_value - km_initial_value)) if km_initial_value is not None and km_final_value is not None else (cost.km_realized or 0)
        cost.notes = notes.strip() or None
        # Percentual é calculado somente sobre o faturamento transportado por este roteiro.
        route_value = db.scalar(select(func.sum(SalesInvoice.total))
                                .select_from(RouteStop)
                                .join(Delivery, RouteStop.delivery_id == Delivery.id)
                                .join(SalesInvoice, Delivery.sales_invoice_id == SalesInvoice.id)
                                .where(RouteStop.route_id == route.id)) or 0
        if freight_percent_value is not None and ("percent" in (charge_type or "").lower() or "%" in (charge_type or "")):
            cost.freight_value = max(0, float(route_value) * float(freight_percent_value or 0) / 100.0)
        else:
            cost.freight_value = max(0, freight_value or 0)
        # Replica somente os valores logísticos derivados no registro de entrega; a NF continua única.
        deliveries = db.scalars(select(Delivery).join(RouteStop, RouteStop.delivery_id == Delivery.id).where(RouteStop.route_id == route.id)).all()
        per_delivery = (cost.freight_value / len(deliveries)) if deliveries and cost.freight_value else 0
        per_km = (cost.km_realized / len(deliveries)) if deliveries and cost.km_realized else 0
        for delivery in deliveries:
            delivery.freight_cost = per_delivery
            delivery.km = per_km
        db.commit()
    return RedirectResponse("/custos-roteiro", status_code=303)


CADASTRO_COLUMN_DEFS = {
    "produtos": [
        ("code", "Código"), ("description", "Produto"), ("ean", "EAN"), ("ncm", "NCM"),
        ("unit", "Unidade"), ("category", "Categoria"), ("erpflex_id", "ID ERPFlex"), ("updated_at", "Atualizado"),
    ],
    "clientes": [
        ("cnpj_cpf", "CNPJ/CPF"), ("name", "Razão social"), ("trade_name", "Fantasia"),
        ("main_address", "Endereço principal"), ("delivery_address", "Endereço de entrega"),
        ("billing_address", "Endereço de cobrança"), ("payment_method", "Forma de pagamento"),
        ("payment_terms", "Condição/prazo"), ("carrier_name", "Transportadora"),
        ("city", "Cidade principal"), ("state", "UF"), ("erpflex_id", "ID ERPFlex"), ("updated_at", "Atualizado"),
    ],
    "fornecedores": [
        ("cnpj_cpf", "CNPJ/CPF"), ("name", "Fornecedor"), ("trade_name", "Fantasia"),
        ("address", "Endereço"), ("district", "Bairro"), ("city", "Cidade"), ("state", "UF"),
        ("zip_code", "CEP"), ("erpflex_id", "ID ERPFlex"), ("updated_at", "Atualizado"),
    ],
    "parceiros": [
        ("cnpj_cpf", "CNPJ/CPF"), ("name", "Razão social"), ("trade_name", "Fantasia"),
        ("roles", "Tipo"), ("city", "Cidade"), ("state", "UF"), ("erpflex_id", "ID ERPFlex"), ("updated_at", "Atualizado"),
    ],
    "bancos": [("external_id", "ID"), ("name", "Banco"), ("code", "Código"), ("updated_at", "Atualizado")],
}

CADASTRO_DEFAULT_COLS = {
    "produtos": ["code", "description", "ean", "ncm", "unit", "category"],
    "clientes": ["cnpj_cpf", "name", "main_address", "delivery_address", "billing_address", "payment_method", "carrier_name"],
    "fornecedores": ["cnpj_cpf", "name", "trade_name", "city", "state", "erpflex_id"],
    "parceiros": ["cnpj_cpf", "name", "trade_name", "roles", "city", "state"],
    "bancos": ["external_id", "name", "code", "updated_at"],
}


def _cadastro_pref(db, request: Request, company_id: int, tipo: str):
    ac = access_context(db, request)
    if not ac.user:
        return None
    return db.scalar(select(UserViewPreference).where(
        UserViewPreference.user_id == ac.user.id,
        UserViewPreference.company_id == company_id,
        UserViewPreference.view_key == f"cadastros:{tipo}",
    ).limit(1))


def _format_dt(value):
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M")
    return value or "—"


def _partner_address(address, number=None, complement=None, district=None, city=None, state=None, zip_code=None):
    first = " ".join(x for x in [str(address or "").strip(), str(number or "").strip()] if x).strip()
    if complement:
        first = (first + " · " + str(complement).strip()).strip(" ·")
    locality = " · ".join(x for x in [str(district or "").strip(), str(city or "").strip(), str(state or "").strip()] if x)
    parts = [x for x in [first, locality, str(zip_code or "").strip()] if x]
    return " — ".join(parts) if parts else "—"


def _repair_partner_master_data(db, cid: int, company: Company, rows: list[Partner]) -> bool:
    """Reaproveita dados já persistidos para corrigir cadastros sem nova chamada externa.

    Clientes são reenriquecidos a partir do raw `clientes`; fornecedores usam o
    `enderEmit` de XMLs NF-e de entrada já armazenados. Isso permite que uma base
    sincronizada em versões antigas se beneficie do parser novo imediatamente.
    """
    changed=False
    states={"AC","AL","AP","AM","BA","CE","DF","ES","GO","MA","MT","MS","MG","PA","PB","PR","PE","PI","RJ","RN","RS","RO","RR","SC","SP","SE","TO"}
    for row in rows:
        before=(row.cnpj_cpf,row.address,row.address_number,row.district,row.city,row.state,row.zip_code,
                row.delivery_address,row.billing_address)
        address_text=str(row.address or "").strip()
        invalid_main = (not address_text) or (len(address_text)==2 and address_text.upper() in states)
        if address_text and len(address_text)==2 and address_text.upper() in states:
            if not row.state:
                row.state=address_text.upper()
            row.address=None
        needs_customer_enrichment = invalid_main or not row.cnpj_cpf or not row.delivery_address or not row.billing_address or not row.payment_method or not row.carrier_name
        if row.role_customer and row.erpflex_id and needs_customer_enrichment:
            raw=db.scalar(select(RawRecord).where(
                RawRecord.company_id==cid, RawRecord.source=="ERPFLEX", RawRecord.module=="clientes",
                RawRecord.external_id==str(row.erpflex_id)
            ).order_by(RawRecord.id.desc()).limit(1))
            if raw:
                try:
                    payload=json.loads(raw.payload_json or "{}")
                except Exception:
                    payload={}
                if isinstance(payload,dict) and payload:
                    # Reaplica o parser completo do parceiro para recuperar também
                    # CNPJ/CPF e demais campos mestre, além dos endereços.
                    _partner(db,cid,"customer",payload,erpflex_id_hint=row.erpflex_id,preferred_partner_id=row.id)
        if row.role_supplier and ((not row.address) or (len(str(row.address).strip())==2 and str(row.address).strip().upper() in states) or not row.cnpj_cpf):
            if row.erpflex_id:
                raw_supplier=db.scalar(select(RawRecord).where(
                    RawRecord.company_id==cid, RawRecord.source=="ERPFLEX", RawRecord.module=="fornecedores",
                    RawRecord.external_id==str(row.erpflex_id)
                ).order_by(RawRecord.id.desc()).limit(1))
                if raw_supplier:
                    try: supplier_payload=json.loads(raw_supplier.payload_json or "{}")
                    except Exception: supplier_payload={}
                    if isinstance(supplier_payload,dict) and supplier_payload:
                        _partner(db,cid,"supplier",supplier_payload,erpflex_id_hint=row.erpflex_id,preferred_partner_id=row.id)
            inv=db.scalar(select(PurchaseInvoice).where(
                PurchaseInvoice.company_id==cid, PurchaseInvoice.supplier_id==row.id
            ).order_by(PurchaseInvoice.issue_date.desc(),PurchaseInvoice.id.desc()).limit(1))
            if inv and inv.erpflex_raw_id:
                raw_purchase=db.get(RawRecord,inv.erpflex_raw_id)
                if raw_purchase:
                    try:
                        purchase_payload=json.loads(raw_purchase.payload_json or "{}")
                    except Exception:
                        purchase_payload={}
                    if isinstance(purchase_payload,dict) and purchase_payload:
                        _partner(db,cid,"supplier",purchase_payload,preferred_partner_id=row.id)
            if inv and inv.xml_text and ((not row.address) or not row.cnpj_cpf):
                try:
                    parsed=parse_nfe(inv.xml_text, company.cnpj or "")
                    _partner(db,cid,"supplier",{},nf_xml=parsed,preferred_partner_id=row.id)
                except Exception:
                    pass
        after=(row.cnpj_cpf,row.address,row.address_number,row.district,row.city,row.state,row.zip_code,
               row.delivery_address,row.billing_address)
        changed = changed or before != after
    if changed:
        db.commit()
    return changed


@app.get("/cadastros", response_class=HTMLResponse)
def cadastros(
    request: Request, tipo: str = "produtos", q: str = "", page: int = 1,
    per_page: int = 0, cols: str = "", save_view: int = 0,
):
    tipo = tipo if tipo in CADASTRO_COLUMN_DEFS else "produtos"
    allowed_pp = {25, 50, 100, 250}
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        pref = _cadastro_pref(db, request, cid, tipo)
        default_cols = CADASTRO_DEFAULT_COLS[tipo]
        pref_cols = []
        if pref and pref.columns_json:
            try:
                pref_cols = [x for x in json.loads(pref.columns_json) if x in dict(CADASTRO_COLUMN_DEFS[tipo])]
            except Exception:
                pref_cols = []
        requested_cols = [x for x in cols.split(",") if x in dict(CADASTRO_COLUMN_DEFS[tipo])] if cols else []
        selected_cols = requested_cols or pref_cols or default_cols
        pp = per_page if per_page in allowed_pp else (pref.per_page if pref and pref.per_page in allowed_pp else 50)
        if save_view and access_context(db, request).user:
            ac = access_context(db, request)
            if not pref:
                pref = UserViewPreference(user_id=ac.user.id, company_id=cid, view_key=f"cadastros:{tipo}")
                db.add(pref)
            pref.columns_json = json.dumps(selected_cols, ensure_ascii=False)
            pref.per_page = pp
            db.commit()
        page = max(1, int(page or 1))
        rows_view = []

        if tipo == "produtos":
            stmt = select(Product).where(Product.company_id == cid)
            count_stmt = select(func.count(Product.id)).where(Product.company_id == cid)
            if q.strip():
                like = f"%{q.strip()}%"
                cond = or_(Product.description.ilike(like), Product.code.ilike(like), Product.ean.ilike(like), Product.ncm.ilike(like), Product.category.ilike(like))
                stmt = stmt.where(cond); count_stmt = count_stmt.where(cond)
            total = db.scalar(count_stmt) or 0
            pages = max(1, (total + pp - 1) // pp)
            page = min(page, pages)
            rows = db.scalars(stmt.order_by(Product.description, Product.code).offset((page-1)*pp).limit(pp)).all()
            for r in rows:
                rows_view.append({"_id": r.id, "_name": r.description or r.code or f"Produto {r.id}",
                    "code": r.code or "—", "description": r.description or "—", "ean": r.ean or "—", "ncm": r.ncm or "—",
                    "unit": r.unit or "—", "category": r.category or "—", "erpflex_id": r.erpflex_id or "—", "updated_at": _format_dt(r.updated_at)})
        elif tipo in {"clientes", "fornecedores", "parceiros"}:
            stmt = select(Partner).where(Partner.company_id == cid)
            count_stmt = select(func.count(Partner.id)).where(Partner.company_id == cid)
            if tipo == "clientes":
                stmt = stmt.where(Partner.role_customer.is_(True)); count_stmt = count_stmt.where(Partner.role_customer.is_(True))
            elif tipo == "fornecedores":
                stmt = stmt.where(Partner.role_supplier.is_(True)); count_stmt = count_stmt.where(Partner.role_supplier.is_(True))
            if q.strip():
                like = f"%{q.strip()}%"
                cond = or_(Partner.name.ilike(like), Partner.trade_name.ilike(like), Partner.cnpj_cpf.ilike(like), Partner.city.ilike(like), Partner.erpflex_id.ilike(like))
                stmt = stmt.where(cond); count_stmt = count_stmt.where(cond)
            total = db.scalar(count_stmt) or 0
            pages = max(1, (total + pp - 1) // pp)
            page = min(page, pages)
            rows = db.scalars(stmt.order_by(Partner.name).offset((page-1)*pp).limit(pp)).all()
            _repair_partner_master_data(db, cid, company, rows)
            for r in rows:
                roles = " / ".join(x for x, ok in (("Cliente", r.role_customer), ("Fornecedor", r.role_supplier)) if ok) or "—"
                rows_view.append({"_id": r.id, "_name": r.name or r.trade_name or f"Parceiro {r.id}",
                    "cnpj_cpf": r.cnpj_cpf or "—", "name": r.name or "—", "trade_name": r.trade_name or "—", "roles": roles,
                    "address": r.address or "—", "district": r.district or "—", "city": r.city or "—", "state": r.state or "—",
                    "zip_code": r.zip_code or "—",
                    "main_address": _partner_address(r.address, r.address_number, r.address_complement, r.district, r.city, r.state, r.zip_code),
                    "delivery_address": _partner_address(r.delivery_address, r.delivery_number, r.delivery_complement, r.delivery_district, r.delivery_city, r.delivery_state, r.delivery_zip_code),
                    "billing_address": _partner_address(r.billing_address, r.billing_number, r.billing_complement, r.billing_district, r.billing_city, r.billing_state, r.billing_zip_code),
                    "payment_method": r.payment_method or "—", "payment_terms": r.payment_terms or "—",
                    "carrier_name": r.carrier_name or "—",
                    "erpflex_id": r.erpflex_id or "—", "updated_at": _format_dt(r.updated_at)})
        else:  # bancos preservados integralmente em raw_records
            stmt = select(RawRecord).where(RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "banks")
            count_stmt = select(func.count(RawRecord.id)).where(RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "banks")
            if q.strip():
                like = f"%{q.strip()}%"
                stmt = stmt.where(RawRecord.payload_json.ilike(like)); count_stmt = count_stmt.where(RawRecord.payload_json.ilike(like))
            total = db.scalar(count_stmt) or 0
            pages = max(1, (total + pp - 1) // pp)
            page = min(page, pages)
            rows = db.scalars(stmt.order_by(RawRecord.id).offset((page-1)*pp).limit(pp)).all()
            for r in rows:
                try: payload = json.loads(r.payload_json or "{}")
                except Exception: payload = {}
                name = str(payload.get("nome") or payload.get("descricao") or payload.get("banco") or payload.get("razao_social") or r.external_id)
                code = str(payload.get("codigo") or payload.get("banco_id") or payload.get("id") or "—")
                rows_view.append({"_id": r.id, "_name": name, "external_id": r.external_id, "name": name, "code": code, "updated_at": _format_dt(r.updated_at)})

        col_map = dict(CADASTRO_COLUMN_DEFS[tipo])
        selected_columns = [(key, col_map[key]) for key in selected_cols if key in col_map]
        all_columns = CADASTRO_COLUMN_DEFS[tipo]
        base = f"/cadastros?tipo={quote_plus(tipo)}&q={quote_plus(q)}&per_page={pp}"
        prev_url = f"{base}&page={page-1}" if page > 1 else None
        next_url = f"{base}&page={page+1}" if page < pages else None
    return render(request, "cadastros.html", company=company, rows=rows_view, tipo=tipo, q=q, page=page, pages=pages,
                  total=total, per_page=pp, selected_columns=selected_columns, selected_keys=selected_cols,
                  all_columns=all_columns, prev_url=prev_url, next_url=next_url)



def _customer_product_relationships(db, company_id: int, customer_id: int) -> list[dict]:
    rows = db.execute(
        select(
            SalesInvoiceItem.product_code, SalesInvoiceItem.product_id, SalesInvoiceItem.description,
            func.sum(SalesInvoiceItem.qty), func.sum(SalesInvoiceItem.total),
            func.count(func.distinct(SalesInvoice.id)), func.min(SalesInvoice.issue_date), func.max(SalesInvoice.issue_date),
        )
        .join(SalesInvoice, SalesInvoice.id == SalesInvoiceItem.sales_invoice_id)
        .where(SalesInvoice.company_id == company_id, SalesInvoice.customer_id == customer_id)
        .group_by(SalesInvoiceItem.product_code, SalesInvoiceItem.product_id, SalesInvoiceItem.description)
        .order_by(func.sum(SalesInvoiceItem.total).desc())
    ).all()
    product_map = {}
    products = db.scalars(select(Product).where(Product.company_id == company_id)).all()
    for p in products:
        if p.code: product_map[("code", str(p.code).strip())] = p
        if p.erpflex_id: product_map[("id", str(p.erpflex_id).strip())] = p
    out=[]
    for code, pid, desc, qty, value, nfs, first_date, last_date in rows:
        prod = product_map.get(("code", str(code or "").strip())) or product_map.get(("id", str(pid or "").strip()))
        history = db.execute(
            select(SalesInvoice.issue_date, SalesInvoice.number, SalesInvoiceItem.qty, SalesInvoiceItem.unit_price, SalesInvoiceItem.total)
            .join(SalesInvoice, SalesInvoice.id == SalesInvoiceItem.sales_invoice_id)
            .where(
                SalesInvoice.company_id == company_id, SalesInvoice.customer_id == customer_id,
                SalesInvoiceItem.product_code == code, SalesInvoiceItem.description == desc,
            )
            .order_by(SalesInvoice.issue_date.desc(), SalesInvoice.id.desc()).limit(50)
        ).all()
        q=float(qty or 0); v=float(value or 0)
        out.append({
            "code": code or (prod.code if prod else "") or "—", "description": (prod.description if prod else "") or desc or "—",
            "category": (prod.category if prod else None) or "—", "subcategory": (prod.subcategory if prod else None) or "—",
            "qty": q, "value": v, "avg_price": (v/q if q else 0), "documents": int(nfs or 0),
            "first_date": first_date or "—", "last_date": last_date or "—", "product_id": prod.id if prod else None,
            "history": [{"date": d or "—", "document": nf or "—", "qty": float(hq or 0), "unit_price": float(up or 0), "value": float(tv or 0)} for d,nf,hq,up,tv in history],
        })
    return out


def _supplier_product_relationships(db, company_id: int, supplier_id: int) -> list[dict]:
    rows = db.execute(
        select(
            PurchaseItem.product_code, PurchaseItem.ean, PurchaseItem.description,
            func.sum(PurchaseItem.qty), func.sum(PurchaseItem.total),
            func.count(func.distinct(PurchaseInvoice.id)), func.min(PurchaseInvoice.issue_date), func.max(PurchaseInvoice.issue_date),
        )
        .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseItem.purchase_invoice_id)
        .where(PurchaseInvoice.company_id == company_id, PurchaseInvoice.supplier_id == supplier_id)
        .group_by(PurchaseItem.product_code, PurchaseItem.ean, PurchaseItem.description)
        .order_by(func.sum(PurchaseItem.total).desc())
    ).all()
    product_map = {}
    products = db.scalars(select(Product).where(Product.company_id == company_id)).all()
    for p in products:
        if p.code: product_map[("code", str(p.code).strip())] = p
        if p.ean: product_map[("ean", str(p.ean).strip())] = p
    out=[]
    for code, ean, desc, qty, value, nfs, first_date, last_date in rows:
        prod = product_map.get(("code", str(code or "").strip())) or product_map.get(("ean", str(ean or "").strip()))
        history = db.execute(
            select(PurchaseInvoice.issue_date, PurchaseInvoice.number, PurchaseItem.qty, PurchaseItem.unit_price, PurchaseItem.total)
            .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseItem.purchase_invoice_id)
            .where(
                PurchaseInvoice.company_id == company_id, PurchaseInvoice.supplier_id == supplier_id,
                PurchaseItem.product_code == code, PurchaseItem.description == desc,
            )
            .order_by(PurchaseInvoice.issue_date.desc(), PurchaseInvoice.id.desc()).limit(50)
        ).all()
        q=float(qty or 0); v=float(value or 0)
        unit_prices=[float(x[3] or 0) for x in history if float(x[3] or 0) > 0]
        out.append({
            "code": code or (prod.code if prod else "") or "—", "description": (prod.description if prod else "") or desc or "—",
            "category": (prod.category if prod else None) or "—", "subcategory": (prod.subcategory if prod else None) or "—",
            "qty": q, "value": v, "avg_price": (v/q if q else 0), "documents": int(nfs or 0),
            "first_date": first_date or "—", "last_date": last_date or "—", "product_id": prod.id if prod else None,
            "min_price": min(unit_prices) if unit_prices else 0, "max_price": max(unit_prices) if unit_prices else 0,
            "history": [{"date": d or "—", "document": nf or "—", "qty": float(hq or 0), "unit_price": float(up or 0), "value": float(tv or 0)} for d,nf,hq,up,tv in history],
        })
    return out


def _product_partner_relationships(db, company_id: int, product: Product) -> dict:
    sales_filters=[]
    if product.code: sales_filters.append(SalesInvoiceItem.product_code == product.code)
    if product.erpflex_id: sales_filters.append(SalesInvoiceItem.product_id == product.erpflex_id)
    purchase_filters=[]
    if product.code: purchase_filters.append(PurchaseItem.product_code == product.code)
    if product.ean: purchase_filters.append(PurchaseItem.ean == product.ean)
    customers=[]; suppliers=[]
    if sales_filters:
        rows=db.execute(
            select(Partner.id, Partner.name, func.sum(SalesInvoiceItem.qty), func.sum(SalesInvoiceItem.total), func.count(func.distinct(SalesInvoice.id)), func.max(SalesInvoice.issue_date))
            .join(SalesInvoice, SalesInvoice.customer_id == Partner.id)
            .join(SalesInvoiceItem, SalesInvoiceItem.sales_invoice_id == SalesInvoice.id)
            .where(Partner.company_id == company_id, or_(*sales_filters))
            .group_by(Partner.id, Partner.name).order_by(func.sum(SalesInvoiceItem.total).desc())
        ).all()
        customers=[{"partner_id":pid,"name":name or "Não identificado","qty":float(q or 0),"value":float(v or 0),"documents":int(n or 0),"last_date":d or "—"} for pid,name,q,v,n,d in rows]
    if purchase_filters:
        rows=db.execute(
            select(Partner.id, Partner.name, func.sum(PurchaseItem.qty), func.sum(PurchaseItem.total), func.count(func.distinct(PurchaseInvoice.id)), func.max(PurchaseInvoice.issue_date))
            .join(PurchaseInvoice, PurchaseInvoice.supplier_id == Partner.id)
            .join(PurchaseItem, PurchaseItem.purchase_invoice_id == PurchaseInvoice.id)
            .where(Partner.company_id == company_id, or_(*purchase_filters))
            .group_by(Partner.id, Partner.name).order_by(func.sum(PurchaseItem.total).desc())
        ).all()
        suppliers=[{"partner_id":pid,"name":name or "Não identificado","qty":float(q or 0),"value":float(v or 0),"documents":int(n or 0),"last_date":d or "—"} for pid,name,q,v,n,d in rows]
    return {"customers": customers, "suppliers": suppliers}

@app.get("/cadastros/{tipo}/{record_id}", response_class=HTMLResponse)
def cadastro_detalhe(request: Request, tipo: str, record_id: int):
    tipo = tipo if tipo in CADASTRO_COLUMN_DEFS else "produtos"
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        summary = []
        detail_sections = []
        raw_rows = []
        relationships = {}
        title = "Detalhe"
        if tipo == "produtos":
            row = db.get(Product, record_id)
            if not row or row.company_id != cid:
                return HTMLResponse("Registro não encontrado.", status_code=404)
            title = row.description or row.code or f"Produto {row.id}"
            summary = [("Código", row.code), ("Descrição", row.description), ("EAN", row.ean), ("NCM", row.ncm), ("Unidade", row.unit), ("Categoria", row.category), ("Subcategoria", row.subcategory), ("ID ERPFlex", row.erpflex_id)]
            relationships = {"kind":"product", **_product_partner_relationships(db, cid, row)}
            if row.erpflex_id:
                raw_rows = db.scalars(select(RawRecord).where(RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", RawRecord.module == "products", RawRecord.external_id == row.erpflex_id).order_by(RawRecord.id.desc()).limit(5)).all()
        elif tipo in {"clientes", "fornecedores", "parceiros"}:
            row = db.get(Partner, record_id)
            if not row or row.company_id != cid:
                return HTMLResponse("Registro não encontrado.", status_code=404)
            title = row.name or row.trade_name or f"Parceiro {row.id}"
            summary = [("CNPJ/CPF", row.cnpj_cpf), ("Razão social", row.name), ("Fantasia", row.trade_name), ("ID ERPFlex", row.erpflex_id)]
            if tipo == "clientes":
                detail_sections = [
                    ("Endereço principal", [
                        ("Endereço", _partner_address(row.address, row.address_number, row.address_complement)),
                        ("Bairro", row.district), ("Cidade", row.city), ("UF", row.state), ("CEP", row.zip_code),
                    ]),
                    ("Endereço de entrega", [
                        ("Endereço", _partner_address(row.delivery_address, row.delivery_number, row.delivery_complement)),
                        ("Bairro", row.delivery_district), ("Cidade", row.delivery_city), ("UF", row.delivery_state), ("CEP", row.delivery_zip_code),
                    ]),
                    ("Endereço de cobrança", [
                        ("Endereço", _partner_address(row.billing_address, row.billing_number, row.billing_complement)),
                        ("Bairro", row.billing_district), ("Cidade", row.billing_city), ("UF", row.billing_state), ("CEP", row.billing_zip_code),
                    ]),
                    ("Condições comerciais", [
                        ("Forma de pagamento", row.payment_method), ("Condição / prazo", row.payment_terms),
                        ("Transportadora", row.carrier_name), ("ID transportadora", row.carrier_erpflex_id),
                    ]),
                ]
            else:
                detail_sections = [("Endereço", [("Endereço", _partner_address(row.address, row.address_number, row.address_complement)), ("Bairro", row.district), ("Cidade", row.city), ("UF", row.state), ("CEP", row.zip_code)])]
            if tipo == "clientes":
                relationships = {"kind":"customer", "products": _customer_product_relationships(db, cid, row.id)}
            elif tipo == "fornecedores":
                relationships = {"kind":"supplier", "products": _supplier_product_relationships(db, cid, row.id)}
            conditions = []
            if row.erpflex_id:
                raw_module = "fornecedores" if tipo == "fornecedores" else "clientes"
                conditions.append(and_(RawRecord.module == raw_module, RawRecord.external_id == row.erpflex_id))
            if row.cnpj_cpf:
                conditions.append(RawRecord.payload_json.ilike(f"%{row.cnpj_cpf}%"))
            if conditions:
                raw_rows = db.scalars(select(RawRecord).where(RawRecord.company_id == cid, RawRecord.source == "ERPFLEX", or_(*conditions)).order_by(RawRecord.id.desc()).limit(12)).all()
        else:
            raw = db.get(RawRecord, record_id)
            if not raw or raw.company_id != cid or raw.module != "banks":
                return HTMLResponse("Registro não encontrado.", status_code=404)
            raw_rows = [raw]
            try: data = json.loads(raw.payload_json or "{}")
            except Exception: data = {}
            title = str(data.get("nome") or data.get("descricao") or data.get("banco") or raw.external_id)
            summary = [("ID", raw.external_id), ("Atualizado", _format_dt(raw.updated_at))]

        payloads = []
        for raw in raw_rows:
            try: data = json.loads(raw.payload_json or "{}")
            except Exception: data = {"raw": raw.payload_json}
            payloads.append({"module": raw.module, "external_id": raw.external_id, "updated_at": _format_dt(raw.updated_at), "data": data, "pretty": json.dumps(data, ensure_ascii=False, indent=2, default=str)})
    return render(request, "cadastro_detalhe.html", company=company, tipo=tipo, title=title, summary=summary, detail_sections=detail_sections, payloads=payloads, relationships=relationships)




# ---------------------------------------------------------------------------
# Roteirizador V46.5 integrado à Plataforma Gestão Integrada (V1.3.89)
# ---------------------------------------------------------------------------

def _plate_normalized(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _plate_end(value: str | None) -> str:
    for ch in reversed(_plate_normalized(value)):
        if ch.isdigit():
            return ch
    return ""


def _log_setting(db, cid: int, key: str, default: str = "") -> str:
    row = db.scalar(select(LogisticsSetting).where(LogisticsSetting.company_id == cid, LogisticsSetting.key == key).limit(1))
    return str(row.value) if row and row.value is not None else default


def _set_log_setting(db, cid: int, key: str, value: str | None):
    row = db.scalar(select(LogisticsSetting).where(LogisticsSetting.company_id == cid, LogisticsSetting.key == key).limit(1))
    if not row:
        row = LogisticsSetting(company_id=cid, key=key, value=str(value or ""))
        db.add(row)
    else:
        row.value = str(value or "")
    return row


def _ensure_rotation_defaults(db, cid: int):
    defaults = {"1":0,"2":0,"3":1,"4":1,"5":2,"6":2,"7":3,"8":3,"9":4,"0":4}
    existing = {r.plate_end for r in db.scalars(select(RotationRule).where(RotationRule.company_id == cid)).all()}
    for final, weekday in defaults.items():
        if final not in existing:
            db.add(RotationRule(company_id=cid, plate_end=final, weekday=weekday))


def _parse_date_only(value: str | None):
    if not value:
        return None
    raw = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except Exception:
            pass
    return None


def _rotation_info(db, cid: int, vehicle: Vehicle, ref_date: date | None = None) -> dict:
    if not vehicle or vehicle.rotation_exempt:
        return {"active": False, "message": "Isento de rodízio" if vehicle and vehicle.rotation_exempt else ""}
    if _log_setting(db, cid, "rodizio_sp_ativo", "1") != "1":
        return {"active": False, "message": ""}
    _ensure_rotation_defaults(db, cid)
    ref_date = ref_date or date.today()
    final = _plate_end(vehicle.plate)
    rule = db.scalar(select(RotationRule).where(RotationRule.company_id == cid, RotationRule.plate_end == final).limit(1)) if final else None
    if not rule or ref_date.weekday() != int(rule.weekday):
        return {"active": False, "message": ""}
    days = ["segunda-feira","terça-feira","quarta-feira","quinta-feira","sexta-feira","sábado","domingo"]
    start1 = _log_setting(db,cid,"rodizio_manha_inicio","07:00"); end1 = _log_setting(db,cid,"rodizio_manha_fim","10:00")
    start2 = _log_setting(db,cid,"rodizio_tarde_inicio","17:00"); end2 = _log_setting(db,cid,"rodizio_tarde_fim","20:00")
    return {"active": True, "message": f"Rodízio {days[ref_date.weekday()]} · placa final {final} ({start1}–{end1} e {start2}–{end2})"}


def _maintenance_summary(db, cid: int, vehicle: Vehicle) -> dict:
    alert_days = int(_log_setting(db,cid,"manutencao_alerta_dias","30") or 30)
    alert_km = int(_log_setting(db,cid,"manutencao_alerta_km","1000") or 1000)
    today = date.today(); km = int(vehicle.current_km or 0)
    rows = db.scalars(select(VehicleMaintenance).where(VehicleMaintenance.company_id==cid, VehicleMaintenance.vehicle_id==vehicle.id, VehicleMaintenance.status!="Concluída").order_by(VehicleMaintenance.id)).all()
    overdue=[]; near=[]
    for m in rows:
        nd=_parse_date_only(m.next_date); nk=int(m.next_km or 0)
        if (nd and nd < today) or (nk and km >= nk): overdue.append(m.description)
        elif (nd and 0 <= (nd-today).days <= alert_days) or (nk and 0 <= nk-km <= alert_km): near.append(m.description)
    if overdue: return {"level":"overdue","message":"Manutenção vencida: "+", ".join(overdue[:2]),"count":len(overdue)}
    if near: return {"level":"near","message":"Próxima manutenção: "+", ".join(near[:2]),"count":len(near)}
    return {"level":"ok","message":"Manutenção em dia","count":0}


def _driver_document_status(db, cid: int, responsible_id: int) -> dict:
    doc = db.scalar(select(DriverDocument).where(DriverDocument.company_id==cid, DriverDocument.responsible_id==responsible_id).limit(1))
    alert_days = int(_log_setting(db,cid,"documentos_alerta_dias","30") or 30)
    today=date.today(); fields=[]
    if doc:
        fields=[("CNH",doc.cnh_expiry),("Toxicológico",doc.toxicology_expiry),("Exame médico",doc.medical_exam_expiry),("Exame psicológico",doc.psychological_exam_expiry),("MOPP",doc.mopp_expiry)]
    overdue=[]; near=[]; missing=[]
    for name,val in fields:
        d=_parse_date_only(val)
        if not val: missing.append(name)
        elif d and d < today: overdue.append(name)
        elif d and (d-today).days <= alert_days: near.append(name)
    if not doc: return {"level":"missing","message":"Documentos não cadastrados","block":False,"doc":None}
    block = _log_setting(db,cid,"bloquear_documento_vencido","0") == "1" and bool(overdue)
    if overdue: msg="Documento vencido: "+", ".join(overdue)
    elif near: msg="Próximo do vencimento: "+", ".join(near)
    elif missing: msg="Cadastro incompleto: "+", ".join(missing)
    else: msg="CNH e exames em dia"
    return {"level":"overdue" if overdue else ("near" if near else ("missing" if missing else "ok")),"message":msg,"block":block,"doc":doc}


def _driver_responsible(db, cid: int, user_id: int | None) -> Responsible | None:
    if not user_id: return None
    link = db.scalar(select(DriverUserLink).where(DriverUserLink.company_id==cid, DriverUserLink.user_id==user_id, DriverUserLink.active.is_(True)).limit(1))
    if not link: return None
    resp=db.get(Responsible,link.responsible_id)
    return resp if resp and resp.company_id==cid and resp.active else None


def _driver_delivery_allowed(db, cid: int, responsible_id: int, delivery_id: int) -> bool:
    direct=db.scalar(select(DeliveryAssignment.id).where(DeliveryAssignment.company_id==cid, DeliveryAssignment.delivery_id==delivery_id, DeliveryAssignment.responsible_id==responsible_id).limit(1))
    if direct: return True
    route_link=db.scalar(select(RouteStop.id).join(Route,RouteStop.route_id==Route.id).where(Route.company_id==cid,Route.responsible_id==responsible_id,RouteStop.delivery_id==delivery_id,Route.status.in_(["PLANEJADO","EM ROTA"])).limit(1))
    return bool(route_link)


def _driver_state(db, cid: int, delivery_id: int, responsible_id: int) -> DriverDeliveryState:
    row=db.scalar(select(DriverDeliveryState).where(DriverDeliveryState.company_id==cid,DriverDeliveryState.delivery_id==delivery_id,DriverDeliveryState.responsible_id==responsible_id).limit(1))
    if not row:
        row=DriverDeliveryState(company_id=cid,delivery_id=delivery_id,responsible_id=responsible_id,status="PENDENTE")
        db.add(row); db.flush()
    return row


def _save_upload(upload: UploadFile | None, folder: Path, allowed: set[str], prefix: str) -> str | None:
    if not upload or not upload.filename: return None
    ext=Path(upload.filename).suffix.lower()
    if ext not in allowed: raise ValueError("Formato de arquivo não permitido.")
    folder.mkdir(parents=True,exist_ok=True)
    filename=f"{prefix}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
    target=folder/filename
    with target.open("wb") as fh:
        shutil.copyfileobj(upload.file,fh)
    return target.relative_to(UPLOADS_DIR).as_posix()



def _bread_norm(value: str | None) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", str(value or "").upper()) if unicodedata.category(ch) != "Mn")


def _is_bread_product(description: str | None) -> bool:
    return "PAO" in _bread_norm(description)


def _bread_group(description: str | None) -> str:
    name = _bread_norm(description)
    if "TORRADO" in name:
        return "Pão Torrado"
    if "FOLHA" in name:
        return "Pão Tipo Folha"
    return "Pão Tradicional"


def _bread_is_box(product_code: str | None) -> bool:
    return "P" in str(product_code or "").upper()


def _bread_latest_date(db, cid: int) -> str:
    rows = db.execute(
        select(SalesInvoice.forecast_date, SalesInvoice.issue_date, SalesInvoiceItem.description)
        .join(SalesInvoiceItem, SalesInvoiceItem.sales_invoice_id == SalesInvoice.id)
        .where(SalesInvoice.company_id == cid)
        .order_by(func.coalesce(SalesInvoice.forecast_date, SalesInvoice.issue_date).desc())
        .limit(5000)
    ).all()
    for forecast, issue, desc in rows:
        if _is_bread_product(desc):
            raw = str(forecast or issue or "")
            if raw:
                return raw[:10]
    return ""


def _bread_production_rows(db, cid: int, target_date: str) -> list[dict]:
    if not target_date:
        return []
    rows = db.execute(
        select(SalesInvoiceItem, SalesInvoice, Delivery)
        .join(SalesInvoice, SalesInvoiceItem.sales_invoice_id == SalesInvoice.id)
        .outerjoin(Delivery, Delivery.sales_invoice_id == SalesInvoice.id)
        .where(SalesInvoice.company_id == cid, func.substr(func.coalesce(SalesInvoice.forecast_date, SalesInvoice.issue_date), 1, 10) == target_date)
        .order_by(SalesInvoice.number, SalesInvoiceItem.description)
    ).all()
    params = db.scalars(select(BreadProductionParameter).where(BreadProductionParameter.company_id == cid)).all()
    pmap = {(str(p.product_code or "").strip(), str(p.product_name or "").strip()): p for p in params}
    out=[]
    for item, inv, delivery in rows:
        if not _is_bread_product(item.description):
            continue
        code=str(item.product_code or item.product_id or "").strip(); name=str(item.description or "").strip(); qty=float(item.qty or 0)
        par=pmap.get((code,name))
        breads_per_batch=float(par.breads_per_batch or 0) if par else 0.0
        breads_per_box=float(par.breads_per_box or 0) if par else 0.0
        in_box=_bread_is_box(code)
        units=qty*breads_per_box if in_box and breads_per_box>0 else qty
        group=_bread_group(name)
        batches=None if group=="Pão Torrado" else (math.ceil(units/breads_per_batch) if breads_per_batch>0 else 0)
        out.append({"invoice":inv,"code":code,"product":name,"qty_informed":qty,"units":units,"group":group,"in_box":in_box,"breads_per_box":breads_per_box,"breads_per_batch":breads_per_batch,"batches":batches,"region":(delivery.region if delivery else None) or "A Classificar"})
    return out


def _bread_summary(rows: list[dict]) -> dict:
    groups={"Pão Tradicional":{},"Pão Torrado":{},"Pão Tipo Folha":{}}
    total_units=0.0; total_batches=0; invoice_ids=set()
    for x in rows:
        key=(x["code"],x["product"]); g=groups[x["group"]]
        if key not in g: g[key]={**x,"units":0.0,"qty_informed":0.0,"invoice_ids":set(),"batches":None if x["group"]=="Pão Torrado" else 0}
        d=g[key]; d["units"]+=x["units"]; d["qty_informed"]+=x["qty_informed"]; d["invoice_ids"].add(x["invoice"].id); invoice_ids.add(x["invoice"].id); total_units+=x["units"]
    final={}; group_totals={}; group_batches={}
    for name,g in groups.items():
        vals=[]; gu=0.0; gb=0
        for d in g.values():
            if name!="Pão Torrado": d["batches"]=math.ceil(d["units"]/d["breads_per_batch"]) if d["breads_per_batch"]>0 else 0; gb+=d["batches"] or 0
            d["qtd_nfs"]=len(d.pop("invoice_ids")); gu+=d["units"]; vals.append(d)
        final[name]=sorted(vals,key=lambda z:z["product"]); group_totals[name]=gu; group_batches[name]=gb; total_batches+=gb
    return {"groups":final,"group_totals":group_totals,"group_batches":group_batches,"total_units":total_units,"total_batches":total_batches,"total_nfs":len(invoice_ids)}


@app.get("/producao-paes", response_class=HTMLResponse)
def producao_paes_integrada(request: Request, data: str = ""):
    with SessionLocal() as db:
        cid,company=company_context(db,request); target=(data or _bread_latest_date(db,cid)).strip(); rows=_bread_production_rows(db,cid,target); summary=_bread_summary(rows)
    return render(request,"producao_paes.html",company=company,data_previsao=target,**summary)


@app.get("/producao-paes/por-regiao", response_class=HTMLResponse)
def producao_paes_regiao_integrada(request: Request, data: str = ""):
    with SessionLocal() as db:
        cid,company=company_context(db,request); target=(data or _bread_latest_date(db,cid)).strip(); rows=_bread_production_rows(db,cid,target)
    regions={}; total_units=0.0; total_batches=0
    for x in rows:
        r=regions.setdefault(x["region"],{"items":{},"units":0.0,"batches":0,"invoice_ids":set()}); key=(x["code"],x["product"])
        if key not in r["items"]: r["items"][key]={**x,"units":0.0,"qty_informed":0.0,"invoice_ids":set(),"batches":None if x["group"]=="Pão Torrado" else 0}
        d=r["items"][key]; d["units"]+=x["units"];d["qty_informed"]+=x["qty_informed"];d["invoice_ids"].add(x["invoice"].id);r["invoice_ids"].add(x["invoice"].id);r["units"]+=x["units"];total_units+=x["units"]
    for r in regions.values():
        vals=[]
        for d in r["items"].values():
            if d["group"]!="Pão Torrado":d["batches"]=math.ceil(d["units"]/d["breads_per_batch"]) if d["breads_per_batch"]>0 else 0;r["batches"]+=d["batches"] or 0;total_batches+=d["batches"] or 0
            d["qtd_nfs"]=len(d.pop("invoice_ids"));vals.append(d)
        r["items"]=sorted(vals,key=lambda z:z["product"]);r["qtd_nfs"]=len(r.pop("invoice_ids"))
    return render(request,"producao_paes_regiao.html",company=company,data_previsao=target,regions=dict(sorted(regions.items())),total_units=total_units,total_batches=total_batches)


@app.get("/producao-paes/parametros", response_class=HTMLResponse)
def parametros_paes(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request)
        params=db.scalars(select(BreadProductionParameter).where(BreadProductionParameter.company_id==cid).order_by(BreadProductionParameter.product_name)).all()
        candidates=db.execute(select(SalesInvoiceItem.product_code,SalesInvoiceItem.product_id,SalesInvoiceItem.description).join(SalesInvoice,SalesInvoiceItem.sales_invoice_id==SalesInvoice.id).where(SalesInvoice.company_id==cid).distinct().order_by(SalesInvoiceItem.description).limit(10000)).all()
        products=[];seen=set()
        for code,pid,desc in candidates:
            if _is_bread_product(desc):
                key=(str(code or pid or ""),str(desc or ""))
                if key not in seen: seen.add(key);products.append(key)
    return render(request,"parametros_paes.html",company=company,params=params,products=products)


@app.post("/producao-paes/parametros")
def salvar_parametro_paes(request: Request, product_code: str=Form(""), product_name: str=Form(...), breads_per_batch: float=Form(0), breads_per_box: float=Form(0)):
    if not product_name.strip() or breads_per_batch<0 or breads_per_box<0:return JSONResponse({"error":"valores inválidos"},status_code=400)
    with SessionLocal() as db:
        cid,_=company_context(db,request); code=product_code.strip(); name=product_name.strip(); row=db.scalar(select(BreadProductionParameter).where(BreadProductionParameter.company_id==cid,BreadProductionParameter.product_code==code,BreadProductionParameter.product_name==name).limit(1))
        if not row: row=BreadProductionParameter(company_id=cid,product_code=code or None,product_name=name);db.add(row)
        row.breads_per_batch=max(0,breads_per_batch);row.breads_per_box=max(0,breads_per_box);db.commit()
    return RedirectResponse("/producao-paes/parametros",status_code=303)


@app.get("/frota", response_class=HTMLResponse)
def frota(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request); _ensure_rotation_defaults(db,cid)
        vehicles=db.scalars(select(Vehicle).where(Vehicle.company_id==cid).order_by(Vehicle.active.desc(),Vehicle.status,Vehicle.plate)).all()
        resp_map={r.id:r for r in db.scalars(select(Responsible).where(Responsible.company_id==cid)).all()}
        cards=[]
        for v in vehicles:
            cards.append({"vehicle":v,"responsible":resp_map.get(v.responsible_id),"rotation":_rotation_info(db,cid,v),"maintenance":_maintenance_summary(db,cid,v)})
        stats={"total":len(vehicles),"available":sum(1 for v in vehicles if v.active and v.status=="Disponível"),"maintenance":sum(1 for v in vehicles if v.status=="Em manutenção"),"rotation":sum(1 for c in cards if c["rotation"]["active"]),"alerts":sum(1 for c in cards if c["maintenance"]["level"] in {"near","overdue"})}
    return render(request,"frota.html",company=company,cards=cards,stats=stats)


@app.get("/frota/veiculos/novo", response_class=HTMLResponse)
def novo_veiculo_page(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request)
        drivers=db.scalars(select(Responsible).where(Responsible.company_id==cid,Responsible.active.is_(True),Responsible.kind.in_(["Motorista Interno","Motorista Externo"])).order_by(Responsible.name)).all()
    return render(request,"veiculo_form.html",company=company,vehicle=None,drivers=drivers)


@app.post("/frota/veiculos/novo")
def novo_veiculo(request: Request, plate: str=Form(...), model: str=Form(...), brand: str=Form(""), year: str=Form(""), vehicle_type: str=Form("Utilitário"), capacity_volumes: int=Form(0), current_km: int=Form(0), responsible_id: int=Form(0), status: str=Form("Disponível"), rotation_exempt: str=Form("0"), notes: str=Form("")):
    clean=_plate_normalized(plate)
    if not clean or not model.strip(): return JSONResponse({"error":"Informe placa e modelo"},status_code=400)
    with SessionLocal() as db:
        cid,_=company_context(db,request)
        if db.scalar(select(Vehicle.id).where(Vehicle.company_id==cid,Vehicle.plate==clean).limit(1)):
            return RedirectResponse("/frota/veiculos/novo?erro=placa",status_code=303)
        db.add(Vehicle(company_id=cid,plate=clean,brand=brand.strip() or None,model=model.strip(),year=int(year) if str(year).strip().isdigit() else None,vehicle_type=vehicle_type,capacity_volumes=max(0,capacity_volumes),current_km=max(0,current_km),responsible_id=responsible_id or None,status=status,rotation_exempt=rotation_exempt=="1",notes=notes.strip() or None)); db.commit()
    return RedirectResponse("/frota",status_code=303)


@app.get("/frota/veiculos/{vehicle_id}/editar", response_class=HTMLResponse)
def editar_veiculo_page(request: Request, vehicle_id: int):
    with SessionLocal() as db:
        cid,company=company_context(db,request); vehicle=db.get(Vehicle,vehicle_id)
        if not vehicle or vehicle.company_id!=cid: return HTMLResponse("Veículo não encontrado",status_code=404)
        drivers=db.scalars(select(Responsible).where(Responsible.company_id==cid,Responsible.active.is_(True),Responsible.kind.in_(["Motorista Interno","Motorista Externo"])).order_by(Responsible.name)).all()
    return render(request,"veiculo_form.html",company=company,vehicle=vehicle,drivers=drivers)


@app.post("/frota/veiculos/{vehicle_id}/editar")
def editar_veiculo(request: Request, vehicle_id: int, plate: str=Form(...), model: str=Form(...), brand: str=Form(""), year: str=Form(""), vehicle_type: str=Form("Utilitário"), capacity_volumes: int=Form(0), current_km: int=Form(0), responsible_id: int=Form(0), status: str=Form("Disponível"), active: str=Form("1"), rotation_exempt: str=Form("0"), notes: str=Form("")):
    with SessionLocal() as db:
        cid,_=company_context(db,request); vehicle=db.get(Vehicle,vehicle_id)
        if not vehicle or vehicle.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        vehicle.plate=_plate_normalized(plate); vehicle.brand=brand.strip() or None; vehicle.model=model.strip(); vehicle.year=int(year) if str(year).strip().isdigit() else None; vehicle.vehicle_type=vehicle_type; vehicle.capacity_volumes=max(0,capacity_volumes); vehicle.current_km=max(0,current_km); vehicle.responsible_id=responsible_id or None; vehicle.status=status; vehicle.active=active=="1"; vehicle.rotation_exempt=rotation_exempt=="1"; vehicle.notes=notes.strip() or None; db.commit()
    return RedirectResponse("/frota",status_code=303)


@app.post("/frota/veiculos/{vehicle_id}/km")
def atualizar_km_veiculo(request: Request, vehicle_id: int, current_km: int=Form(...)):
    with SessionLocal() as db:
        cid,_=company_context(db,request); vehicle=db.get(Vehicle,vehicle_id)
        if not vehicle or vehicle.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        vehicle.current_km=max(0,current_km); db.commit()
    return RedirectResponse("/frota",status_code=303)


@app.get("/frota/veiculos/{vehicle_id}/manutencoes", response_class=HTMLResponse)
def manutencoes_veiculo(request: Request, vehicle_id: int):
    with SessionLocal() as db:
        cid,company=company_context(db,request); vehicle=db.get(Vehicle,vehicle_id)
        if not vehicle or vehicle.company_id!=cid: return HTMLResponse("Veículo não encontrado",status_code=404)
        responsible=db.get(Responsible,vehicle.responsible_id) if vehicle.responsible_id else None
        rows=db.scalars(select(VehicleMaintenance).where(VehicleMaintenance.company_id==cid,VehicleMaintenance.vehicle_id==vehicle_id).order_by(VehicleMaintenance.id.desc())).all()
        today=date.today()
        annotated=[]
        for m in rows:
            nd=_parse_date_only(m.next_date); overdue=m.status!="Concluída" and ((nd and nd<today) or (m.next_km and vehicle.current_km>=m.next_km))
            annotated.append({"row":m,"overdue":bool(overdue)})
    return render(request,"manutencoes_veiculo.html",company=company,vehicle=vehicle,responsible=responsible,rows=annotated)


@app.post("/frota/veiculos/{vehicle_id}/manutencoes")
def criar_manutencao_veiculo(request: Request, vehicle_id: int, maintenance_type: str=Form("Preventiva"), description: str=Form(...), action: str=Form("programar"), last_date: str=Form(""), last_km: str=Form(""), completed_date: str=Form(""), completed_km: str=Form(""), interval_days: int=Form(0), interval_km: int=Form(0), next_date: str=Form(""), next_km: str=Form(""), cost: float=Form(0), supplier: str=Form(""), document_number: str=Form(""), notes: str=Form(""), receipt: UploadFile|None=File(None)):
    with SessionLocal() as db:
        cid,_=company_context(db,request); vehicle=db.get(Vehicle,vehicle_id)
        if not vehicle or vehicle.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        done=action=="realizada"; base_date=(completed_date or last_date or (date.today().isoformat() if done else "")).strip(); base_km=int(completed_km or last_km or vehicle.current_km or 0) if str(completed_km or last_km or vehicle.current_km or 0).strip() else 0
        nd=next_date.strip() or None; nk=int(next_km) if str(next_km).strip().isdigit() else None
        d0=_parse_date_only(base_date)
        if not nd and d0 and interval_days: nd=(d0+timedelta(days=interval_days)).isoformat()
        if not nk and interval_km: nk=base_km+interval_km
        path=_save_upload(receipt,UPLOADS_DIR/"manutencoes"/str(vehicle_id),{".jpg",".jpeg",".png",".webp",".pdf"},"nf")
        row=VehicleMaintenance(company_id=cid,vehicle_id=vehicle_id,maintenance_type=maintenance_type,description=description.strip(),last_date=base_date or None,last_km=base_km or None,interval_days=max(0,interval_days),interval_km=max(0,interval_km),next_date=nd,next_km=nk,status="Concluída" if done else "Programada",cost=max(0,cost or 0),supplier=supplier.strip() or None,document_number=document_number.strip() or None,receipt_path=path,notes=notes.strip() or None,completed_at=datetime.utcnow() if done else None)
        db.add(row)
        if done and base_km>vehicle.current_km: vehicle.current_km=base_km
        if done and (nd or nk): db.add(VehicleMaintenance(company_id=cid,vehicle_id=vehicle_id,maintenance_type=maintenance_type,description=description.strip(),last_date=base_date or None,last_km=base_km or None,interval_days=max(0,interval_days),interval_km=max(0,interval_km),next_date=nd,next_km=nk,status="Programada",notes="Gerada automaticamente após manutenção realizada"))
        db.commit()
    return RedirectResponse(f"/frota/veiculos/{vehicle_id}/manutencoes",status_code=303)


@app.post("/frota/manutencoes/{maintenance_id}/concluir")
def concluir_manutencao(request: Request, maintenance_id: int, completed_date: str=Form(""), completed_km: int=Form(0), cost: float=Form(0), supplier: str=Form(""), document_number: str=Form(""), notes: str=Form(""), receipt: UploadFile|None=File(None)):
    with SessionLocal() as db:
        cid,_=company_context(db,request); row=db.get(VehicleMaintenance,maintenance_id)
        if not row or row.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        vehicle=db.get(Vehicle,row.vehicle_id); done_date=completed_date.strip() or date.today().isoformat(); km=completed_km or (vehicle.current_km if vehicle else 0)
        row.status="Concluída"; row.last_date=done_date; row.last_km=km; row.completed_at=datetime.utcnow(); row.cost=max(0,cost or row.cost or 0); row.supplier=supplier.strip() or row.supplier; row.document_number=document_number.strip() or row.document_number; row.notes=notes.strip() or row.notes
        newpath=_save_upload(receipt,UPLOADS_DIR/"manutencoes"/str(row.vehicle_id),{".jpg",".jpeg",".png",".webp",".pdf"},"nf")
        if newpath: row.receipt_path=newpath
        d0=_parse_date_only(done_date); nd=(d0+timedelta(days=row.interval_days)).isoformat() if d0 and row.interval_days else row.next_date; nk=km+row.interval_km if row.interval_km else row.next_km
        if vehicle and km>vehicle.current_km: vehicle.current_km=km
        if nd or nk: db.add(VehicleMaintenance(company_id=cid,vehicle_id=row.vehicle_id,maintenance_type=row.maintenance_type,description=row.description,last_date=done_date,last_km=km,interval_days=row.interval_days,interval_km=row.interval_km,next_date=nd,next_km=nk,status="Programada",notes="Gerada automaticamente após conclusão"))
        db.commit(); vid=row.vehicle_id
    return RedirectResponse(f"/frota/veiculos/{vid}/manutencoes",status_code=303)


@app.get("/responsaveis/{responsible_id}/documentos", response_class=HTMLResponse)
def documentos_motorista(request: Request, responsible_id: int):
    with SessionLocal() as db:
        cid,company=company_context(db,request); responsible=db.get(Responsible,responsible_id)
        if not responsible or responsible.company_id!=cid: return HTMLResponse("Responsável não encontrado",status_code=404)
        doc=db.scalar(select(DriverDocument).where(DriverDocument.company_id==cid,DriverDocument.responsible_id==responsible_id).limit(1)); status=_driver_document_status(db,cid,responsible_id)
    return render(request,"documentos_motorista.html",company=company,responsible=responsible,doc=doc,status=status)


@app.post("/responsaveis/{responsible_id}/documentos")
def salvar_documentos_motorista(request: Request, responsible_id: int, cnh_number: str=Form(""), cnh_category: str=Form(""), cnh_expiry: str=Form(""), toxicology_collection_date: str=Form(""), toxicology_expiry: str=Form(""), medical_exam_expiry: str=Form(""), psychological_exam_expiry: str=Form(""), mopp_expiry: str=Form(""), notes: str=Form("")):
    with SessionLocal() as db:
        cid,_=company_context(db,request); responsible=db.get(Responsible,responsible_id)
        if not responsible or responsible.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        doc=db.scalar(select(DriverDocument).where(DriverDocument.company_id==cid,DriverDocument.responsible_id==responsible_id).limit(1))
        if not doc: doc=DriverDocument(company_id=cid,responsible_id=responsible_id); db.add(doc)
        doc.cnh_number=cnh_number.strip() or None; doc.cnh_category=cnh_category.strip() or None; doc.cnh_expiry=cnh_expiry or None; doc.toxicology_collection_date=toxicology_collection_date or None; doc.toxicology_expiry=toxicology_expiry or None; doc.medical_exam_expiry=medical_exam_expiry or None; doc.psychological_exam_expiry=psychological_exam_expiry or None; doc.mopp_expiry=mopp_expiry or None; doc.notes=notes.strip() or None; db.commit()
    return RedirectResponse(f"/responsaveis/{responsible_id}/documentos",status_code=303)


@app.post("/responsaveis/{responsible_id}/vincular-usuario")
def vincular_usuario_motorista(request: Request, responsible_id: int, user_id: int=Form(0)):
    with SessionLocal() as db:
        cid,_=company_context(db,request); resp=db.get(Responsible,responsible_id)
        if not resp or resp.company_id!=cid: return JSONResponse({"error":"não encontrado"},status_code=404)
        if user_id:
            old=db.scalar(select(DriverUserLink).where(DriverUserLink.company_id==cid,DriverUserLink.user_id==user_id).limit(1))
            if old: old.responsible_id=responsible_id; old.active=True
            else: db.add(DriverUserLink(company_id=cid,user_id=user_id,responsible_id=responsible_id,active=True))
        else:
            links=db.scalars(select(DriverUserLink).where(DriverUserLink.company_id==cid,DriverUserLink.responsible_id==responsible_id)).all()
            for link in links: db.delete(link)
        db.commit()
    return RedirectResponse("/responsaveis",status_code=303)


@app.get("/rodizio-logistica", response_class=HTMLResponse)
def rodizio_logistica(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request); _ensure_rotation_defaults(db,cid); db.commit()
        rules={r.plate_end:r.weekday for r in db.scalars(select(RotationRule).where(RotationRule.company_id==cid)).all()}
        cfg={k:_log_setting(db,cid,k,v) for k,v in {"rodizio_sp_ativo":"1","rodizio_manha_inicio":"07:00","rodizio_manha_fim":"10:00","rodizio_tarde_inicio":"17:00","rodizio_tarde_fim":"20:00","manutencao_alerta_dias":"30","manutencao_alerta_km":"1000","documentos_alerta_dias":"30","bloquear_documento_vencido":"0"}.items()}
    return render(request,"rodizio_logistica.html",company=company,rules=rules,cfg=cfg)


@app.post("/rodizio-logistica")
def salvar_rodizio_logistica(request: Request, rodizio_sp_ativo: str=Form("1"), rodizio_manha_inicio: str=Form("07:00"), rodizio_manha_fim: str=Form("10:00"), rodizio_tarde_inicio: str=Form("17:00"), rodizio_tarde_fim: str=Form("20:00"), manutencao_alerta_dias: int=Form(30), manutencao_alerta_km: int=Form(1000), documentos_alerta_dias: int=Form(30), bloquear_documento_vencido: str=Form("0"), final_0: int=Form(4), final_1: int=Form(0), final_2: int=Form(0), final_3: int=Form(1), final_4: int=Form(1), final_5: int=Form(2), final_6: int=Form(2), final_7: int=Form(3), final_8: int=Form(3), final_9: int=Form(4)):
    with SessionLocal() as db:
        cid,_=company_context(db,request)
        for k,v in {"rodizio_sp_ativo":rodizio_sp_ativo,"rodizio_manha_inicio":rodizio_manha_inicio,"rodizio_manha_fim":rodizio_manha_fim,"rodizio_tarde_inicio":rodizio_tarde_inicio,"rodizio_tarde_fim":rodizio_tarde_fim,"manutencao_alerta_dias":str(manutencao_alerta_dias),"manutencao_alerta_km":str(manutencao_alerta_km),"documentos_alerta_dias":str(documentos_alerta_dias),"bloquear_documento_vencido":bloquear_documento_vencido}.items(): _set_log_setting(db,cid,k,v)
        vals={"0":final_0,"1":final_1,"2":final_2,"3":final_3,"4":final_4,"5":final_5,"6":final_6,"7":final_7,"8":final_8,"9":final_9}
        for final,weekday in vals.items():
            row=db.scalar(select(RotationRule).where(RotationRule.company_id==cid,RotationRule.plate_end==final).limit(1))
            if row: row.weekday=weekday
            else: db.add(RotationRule(company_id=cid,plate_end=final,weekday=weekday))
        db.commit()
    return RedirectResponse("/rodizio-logistica",status_code=303)


@app.get("/ponto-partida-logistica", response_class=HTMLResponse)
def ponto_partida_logistica(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request); point=db.scalar(select(LogisticsStartPoint).where(LogisticsStartPoint.company_id==cid).limit(1))
    return render(request,"ponto_partida_logistica.html",company=company,point=point)


@app.post("/ponto-partida-logistica")
def salvar_ponto_partida(request: Request, name: str=Form(""), address: str=Form(""), city: str=Form(""), state: str=Form(""), zip_code: str=Form(""), latitude: str=Form(""), longitude: str=Form("")):
    def f(v):
        try:return float(str(v).replace(",",".")) if str(v).strip() else None
        except:return None
    with SessionLocal() as db:
        cid,_=company_context(db,request); point=db.scalar(select(LogisticsStartPoint).where(LogisticsStartPoint.company_id==cid).limit(1))
        if not point: point=LogisticsStartPoint(company_id=cid); db.add(point)
        point.name=name.strip() or None; point.address=address.strip() or None; point.city=city.strip() or None; point.state=state.strip().upper() or None; point.zip_code=zip_code.strip() or None; point.latitude=f(latitude); point.longitude=f(longitude); db.commit()
    return RedirectResponse("/ponto-partida-logistica",status_code=303)


def _route_address(invoice: SalesInvoice, partner: Partner|None) -> str:
    return endereco_entrega_efetivo(invoice,partner).get("query","")


def _route_opt_local_order(stops_data: list[dict], route_date: date) -> list[int]:
    weekday_fields=["mon","tue","wed","thu","fri","sat","sun"]
    def score(item):
        rule=item.get("rule"); penalty={"Crítica":-300000,"Alta":-200000,"Normal":0,"Baixa":100000}.get((rule.priority if rule else "Normal") or "Normal",0)
        if rule and not bool(getattr(rule,weekday_fields[route_date.weekday()],True)): penalty+=1000000
        window=(rule.window_start if rule else "") or "99:99"
        return (penalty,window,item["current_order"])
    return [x["delivery"].id for x in sorted(stops_data,key=score)]


def _google_route_matrix_addresses(origins: list[str], destinations: list[str]) -> dict:
    key=(os.getenv("GOOGLE_ROUTES_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY") or "").strip()
    if not key: return {}
    try:
        import httpx
        payload={"origins":[{"waypoint":{"address":x}} for x in origins],"destinations":[{"waypoint":{"address":x}} for x in destinations],"travelMode":"DRIVE","routingPreference":"TRAFFIC_UNAWARE"}
        headers={"Content-Type":"application/json","X-Goog-Api-Key":key,"X-Goog-FieldMask":"originIndex,destinationIndex,condition,distanceMeters,duration"}
        r=httpx.post("https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix",json=payload,headers=headers,timeout=60)
        if r.status_code>=400:return {}
        try:data=r.json()
        except Exception:return {}
        if isinstance(data,dict):data=data.get("elements") or data.get("routeMatrixElements") or [data]
        out={}
        for el in data or []:
            dur=str(el.get("duration") or "0s").rstrip("s")
            try:dur_s=int(float(dur))
            except:dur_s=0
            out[(int(el.get("originIndex",0)),int(el.get("destinationIndex",0))) ]={"distance":int(el.get("distanceMeters") or 0),"duration":dur_s}
        return out
    except Exception:
        return {}


def _route_opt_with_distance(stops_data: list[dict], origin_address: str, route_date: date) -> tuple[list[int],dict]:
    if not origin_address or not stops_data:return _route_opt_local_order(stops_data,route_date),{}
    addresses=[x["address"] for x in stops_data]
    if any(not a for a in addresses):return _route_opt_local_order(stops_data,route_date),{}
    matrix=_google_route_matrix_addresses([origin_address]+addresses,addresses)
    if not matrix:return _route_opt_local_order(stops_data,route_date),{}
    remaining=set(range(len(stops_data))); order=[]; prev_origin=0; totals={}; total_d=0; total_t=0
    weekday_fields=["mon","tue","wed","thu","fri","sat","sun"]
    while remaining:
        best=None;best_score=None
        for idx in remaining:
            leg=matrix.get((prev_origin,idx),{}); dur=int(leg.get("duration") or 10**8); rule=stops_data[idx].get("rule")
            penalty={"Crítica":-3600,"Alta":-1800,"Normal":0,"Baixa":900}.get((rule.priority if rule else "Normal") or "Normal",0)
            if rule and not bool(getattr(rule,weekday_fields[route_date.weekday()],True)):penalty+=10**7
            score=dur+penalty
            if best_score is None or score<best_score:best_score=score;best=idx
        order.append(stops_data[best]["delivery"].id); remaining.remove(best); leg=matrix.get((prev_origin,best),{}); total_d+=int(leg.get("distance") or 0); total_t+=int(leg.get("duration") or 0); totals[stops_data[best]["delivery"].id]={"distance":int(leg.get("distance") or 0),"duration":int(leg.get("duration") or 0)}; prev_origin=best+1
    return order,{"legs":totals,"distance":total_d,"duration":total_t}


@app.get("/otimizacao-rota/{route_id}", response_class=HTMLResponse)
def otimizacao_rota(request: Request, route_id: int):
    with SessionLocal() as db:
        cid,company=company_context(db,request); route=db.get(Route,route_id)
        if not route or route.company_id!=cid:return HTMLResponse("Roteiro não encontrado",status_code=404)
        responsible=db.get(Responsible,route.responsible_id); point=db.scalar(select(LogisticsStartPoint).where(LogisticsStartPoint.company_id==cid).limit(1))
        rows=db.execute(select(RouteStop,Delivery,SalesInvoice,Partner).join(Delivery,RouteStop.delivery_id==Delivery.id).join(SalesInvoice,Delivery.sales_invoice_id==SalesInvoice.id).outerjoin(Partner,SalesInvoice.customer_id==Partner.id).where(RouteStop.route_id==route_id).order_by(RouteStop.stop_order)).all()
        opt=db.scalar(select(RouteOptimization).where(RouteOptimization.company_id==cid,RouteOptimization.route_id==route_id).order_by(RouteOptimization.id.desc()).limit(1))
        suggested=[]
        if opt: suggested=db.execute(select(RouteOptimizationStop,Delivery,SalesInvoice,Partner).join(Delivery,RouteOptimizationStop.delivery_id==Delivery.id).join(SalesInvoice,Delivery.sales_invoice_id==SalesInvoice.id).outerjoin(Partner,SalesInvoice.customer_id==Partner.id).where(RouteOptimizationStop.optimization_id==opt.id).order_by(RouteOptimizationStop.suggested_order)).all()
    return render(request,"otimizacao_rota.html",company=company,route=route,responsible=responsible,point=point,rows=rows,opt=opt,suggested=suggested,routes_configured=bool((os.getenv("GOOGLE_ROUTES_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY") or "").strip()))


@app.post("/otimizacao-rota/{route_id}/gerar")
def gerar_otimizacao_rota(request: Request, route_id: int):
    with SessionLocal() as db:
        cid,_=company_context(db,request); route=db.get(Route,route_id)
        if not route or route.company_id!=cid:return JSONResponse({"error":"não encontrado"},status_code=404)
        rows=db.execute(select(RouteStop,Delivery,SalesInvoice,Partner).join(Delivery,RouteStop.delivery_id==Delivery.id).join(SalesInvoice,Delivery.sales_invoice_id==SalesInvoice.id).outerjoin(Partner,SalesInvoice.customer_id==Partner.id).where(RouteStop.route_id==route_id).order_by(RouteStop.stop_order)).all()
        data=[]
        for stop,d,inv,p in rows:
            rule=None
            if p and p.cnpj_cpf:rule=db.scalar(select(DeliveryRule).where(DeliveryRule.company_id==cid,DeliveryRule.customer_cnpj==p.cnpj_cpf,DeliveryRule.active.is_(True)).order_by(DeliveryRule.id.desc()).limit(1))
            data.append({"stop":stop,"delivery":d,"invoice":inv,"partner":p,"address":_route_address(inv,p),"rule":rule,"current_order":stop.stop_order})
        point=db.scalar(select(LogisticsStartPoint).where(LogisticsStartPoint.company_id==cid).limit(1)); origin=", ".join(x for x in [point.address if point else None,point.city if point else None,point.state if point else None,point.zip_code if point else None] if x)
        route_day=_parse_date_only(route.route_date) or date.today(); order,metrics=_route_opt_with_distance(data,origin,route_day)
        provider="Google Routes + regras locais" if metrics else "Regras locais (sem matriz de distância)"
        opt=RouteOptimization(company_id=cid,route_id=route_id,origin_type="empresa",origin_description=(point.name if point else "Empresa"),provider=provider,status="Sugestão",distance_optimized_m=int(metrics.get("distance",0)),duration_optimized_s=int(metrics.get("duration",0))); db.add(opt); db.flush()
        by_delivery={x["delivery"].id:x for x in data}
        for pos,did in enumerate(order,1):
            x=by_delivery[did]; leg=(metrics.get("legs",{}) or {}).get(did,{})
            rule=x.get("rule"); summary=""
            if rule:summary=" · ".join(y for y in [rule.priority if rule.priority!="Normal" else "",f"{rule.window_start or '--:--'}–{rule.window_end or '--:--'}" if rule.window_start or rule.window_end else "",f"parada {rule.stop_minutes or 10} min"] if y)
            db.add(RouteOptimizationStop(optimization_id=opt.id,delivery_id=did,suggested_order=pos,distance_previous_m=int(leg.get("distance",0)),duration_previous_s=int(leg.get("duration",0)),rule_summary=summary or None))
        db.commit()
    return RedirectResponse(f"/otimizacao-rota/{route_id}",status_code=303)


@app.post("/otimizacao-rota/{route_id}/aplicar")
def aplicar_otimizacao_rota(request: Request, route_id: int):
    with SessionLocal() as db:
        cid,_=company_context(db,request); route=db.get(Route,route_id)
        if not route or route.company_id!=cid:return JSONResponse({"error":"não encontrado"},status_code=404)
        opt=db.scalar(select(RouteOptimization).where(RouteOptimization.company_id==cid,RouteOptimization.route_id==route_id,RouteOptimization.status=="Sugestão").order_by(RouteOptimization.id.desc()).limit(1))
        if not opt:return RedirectResponse(f"/otimizacao-rota/{route_id}",status_code=303)
        suggestions=db.scalars(select(RouteOptimizationStop).where(RouteOptimizationStop.optimization_id==opt.id).order_by(RouteOptimizationStop.suggested_order)).all()
        for sug in suggestions:
            stop=db.scalar(select(RouteStop).where(RouteStop.route_id==route_id,RouteStop.delivery_id==sug.delivery_id).limit(1))
            if stop:stop.stop_order=sug.suggested_order
        opt.status="Aplicada";opt.applied_at=datetime.utcnow();db.commit()
    return RedirectResponse(f"/roteiros/{route_id}?msg=otimizado",status_code=303)


@app.get("/motorista", response_class=HTMLResponse)
def portal_motorista(request: Request):
    with SessionLocal() as db:
        cid,company=company_context(db,request); ac=access_context(db,request); responsible=_driver_responsible(db,cid,ac.user.id if ac.user else None)
        if not responsible:return render(request,"portal_motorista.html",company=company,responsible=None,deliveries=[],totals={},notices=[],error="Seu usuário ainda não está vinculado a um motorista. Solicite o vínculo ao administrador.")
        rows=db.execute(select(RouteStop,Route,Delivery,SalesInvoice,Partner).join(Route,RouteStop.route_id==Route.id).join(Delivery,RouteStop.delivery_id==Delivery.id).join(SalesInvoice,Delivery.sales_invoice_id==SalesInvoice.id).outerjoin(Partner,SalesInvoice.customer_id==Partner.id).where(Route.company_id==cid,Route.responsible_id==responsible.id,Route.status.in_(["PLANEJADO","EM ROTA"])).order_by(Route.route_date,RouteStop.stop_order)).all()
        out=[]
        for stop,route,d,inv,p in rows:
            state=_driver_state(db,cid,d.id,responsible.id); out.append({"stop":stop,"route":route,"delivery":d,"invoice":inv,"partner":p,"state":state,"address":endereco_entrega_efetivo(inv,p)})
        notices=db.scalars(select(DeliveryNotice).where(DeliveryNotice.company_id==cid,DeliveryNotice.responsible_id==responsible.id,DeliveryNotice.active.is_(True)).order_by(DeliveryNotice.id.desc())).all(); db.commit()
        totals={"total":len(out),"pending":sum(1 for x in out if x["delivery"].status in {"PENDENTE","ROTEIRIZADA","REPROGRAMADA"}),"route":sum(1 for x in out if x["delivery"].status=="EM ROTA"),"delivered":sum(1 for x in out if x["delivery"].status=="ENTREGUE"),"occurrences":sum(1 for x in out if x["delivery"].status=="OCORRENCIA")}
    return render(request,"portal_motorista.html",company=company,responsible=responsible,deliveries=out,totals=totals,notices=notices,error="")


@app.post("/motorista/entrega/{delivery_id}/iniciar")
def motorista_iniciar_entrega(request: Request, delivery_id: int, client_time: str=Form(""), timezone_offset_min: str=Form("")):
    with SessionLocal() as db:
        cid,_=company_context(db,request); ac=access_context(db,request); resp=_driver_responsible(db,cid,ac.user.id if ac.user else None)
        if not resp or not _driver_delivery_allowed(db,cid,resp.id,delivery_id):return JSONResponse({"error":"entrega não vinculada"},status_code=403)
        d=db.get(Delivery,delivery_id); state=_driver_state(db,cid,delivery_id,resp.id); state.status="EM ROTA";state.client_started_at=client_time or state.client_started_at;state.server_started_at=state.server_started_at or datetime.utcnow();state.timezone_offset_min=int(timezone_offset_min) if str(timezone_offset_min).lstrip('-').isdigit() else None;_set_delivery_status(db,cid,d,"EM ROTA","Iniciada pelo portal do motorista","MOTORISTA_INICIO")
        route=db.scalar(select(Route).join(RouteStop,RouteStop.route_id==Route.id).where(Route.company_id==cid,Route.responsible_id==resp.id,RouteStop.delivery_id==delivery_id,Route.status=="PLANEJADO").order_by(Route.id.desc()).limit(1))
        if route: route.status="EM ROTA"; route.started_at=route.started_at or datetime.utcnow()
        db.commit()
    return RedirectResponse("/motorista",status_code=303)


@app.post("/motorista/entrega/{delivery_id}/concluir")
def motorista_concluir_entrega(request: Request, delivery_id: int, client_time: str=Form(""), timezone_offset_min: str=Form(""), note: str=Form("")):
    with SessionLocal() as db:
        cid,_=company_context(db,request); ac=access_context(db,request); resp=_driver_responsible(db,cid,ac.user.id if ac.user else None)
        if not resp or not _driver_delivery_allowed(db,cid,resp.id,delivery_id):return JSONResponse({"error":"entrega não vinculada"},status_code=403)
        d=db.get(Delivery,delivery_id); state=_driver_state(db,cid,delivery_id,resp.id);state.status="ENTREGUE";state.client_delivered_at=client_time or None;state.server_delivered_at=datetime.utcnow();state.timezone_offset_min=int(timezone_offset_min) if str(timezone_offset_min).lstrip('-').isdigit() else None;state.delivery_note=note.strip() or None;_set_delivery_status(db,cid,d,"ENTREGUE",note or "Concluída pelo portal do motorista","MOTORISTA_ENTREGA");db.commit()
    return RedirectResponse("/motorista",status_code=303)


@app.post("/motorista/entrega/{delivery_id}/ocorrencia")
def motorista_ocorrencia(request: Request, delivery_id: int, occurrence_type: str=Form(...), note: str=Form(""), photos: list[UploadFile]=File([])):
    allowed={"Cliente ausente","Recusado","Endereço não localizado","Divergência de volumes","Produto avariado","Fora do horário","Reentrega","Outros"}
    if occurrence_type not in allowed:return JSONResponse({"error":"tipo inválido"},status_code=400)
    with SessionLocal() as db:
        cid,_=company_context(db,request);ac=access_context(db,request);resp=_driver_responsible(db,cid,ac.user.id if ac.user else None)
        if not resp or not _driver_delivery_allowed(db,cid,resp.id,delivery_id):return JSONResponse({"error":"entrega não vinculada"},status_code=403)
        d=db.get(Delivery,delivery_id);occ=DeliveryOccurrence(company_id=cid,delivery_id=delivery_id,responsible_id=resp.id,occurrence_type=occurrence_type,note=note.strip() or None);db.add(occ);db.flush();state=_driver_state(db,cid,delivery_id,resp.id);state.status="OCORRENCIA";_set_delivery_status(db,cid,d,"OCORRENCIA",note or occurrence_type,"MOTORISTA_OCORRENCIA")
        for idx,photo in enumerate((photos or [])[:8],1):
            try:path=_save_upload(photo,UPLOADS_DIR/"ocorrencias"/str(occ.id),{".jpg",".jpeg",".png",".webp"},f"foto_{idx}")
            except ValueError:continue
            if path:db.add(DeliveryOccurrencePhoto(company_id=cid,occurrence_id=occ.id,file_path=path,original_name=photo.filename))
        db.commit()
    return RedirectResponse("/motorista",status_code=303)


@app.post("/motorista/localizacao")
async def motorista_localizacao(request: Request):
    payload=await request.json()
    try:lat=float(payload.get("latitude"));lng=float(payload.get("longitude"));acc=float(payload.get("accuracy_m")) if payload.get("accuracy_m") not in (None,"") else None
    except Exception:return JSONResponse({"ok":False,"error":"localização inválida"},status_code=400)
    with SessionLocal() as db:
        cid,_=company_context(db,request);ac=access_context(db,request);resp=_driver_responsible(db,cid,ac.user.id if ac.user else None)
        if not resp:return JSONResponse({"ok":False,"error":"motorista não vinculado"},status_code=403)
        db.add(DriverLocation(company_id=cid,responsible_id=resp.id,latitude=lat,longitude=lng,accuracy_m=acc,captured_at_client=str(payload.get("captured_at_client") or "") or None));db.commit()
    return {"ok":True}


@app.post("/motorista/avisos/{notice_id}/lido")
def motorista_aviso_lido(request: Request, notice_id: int):
    with SessionLocal() as db:
        cid,_=company_context(db,request);ac=access_context(db,request);resp=_driver_responsible(db,cid,ac.user.id if ac.user else None);notice=db.get(DeliveryNotice,notice_id)
        if not resp or not notice or notice.company_id!=cid or notice.responsible_id!=resp.id:return JSONResponse({"error":"não encontrado"},status_code=404)
        notice.read_at=datetime.utcnow();db.commit()
    return RedirectResponse("/motorista",status_code=303)


@app.post("/painel-entregas/aviso/{delivery_id}")
def criar_aviso_entrega(request: Request, delivery_id: int, message: str=Form(...), priority: str=Form("Normal")):
    with SessionLocal() as db:
        cid,_=company_context(db,request);ac=access_context(db,request);d=db.get(Delivery,delivery_id)
        if not d or d.company_id!=cid:return JSONResponse({"error":"não encontrado"},status_code=404)
        a=db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.company_id==cid,DeliveryAssignment.delivery_id==delivery_id).limit(1));rid=a.responsible_id if a else None
        if not rid:
            route=db.scalar(select(Route).join(RouteStop,RouteStop.route_id==Route.id).where(Route.company_id==cid,RouteStop.delivery_id==delivery_id,Route.status.in_(["PLANEJADO","EM ROTA"])).order_by(Route.id.desc()).limit(1));rid=route.responsible_id if route else None
        if not rid:return RedirectResponse(f"/entregas/{delivery_id}?msg=sem-responsavel",status_code=303)
        db.add(DeliveryNotice(company_id=cid,delivery_id=delivery_id,responsible_id=rid,message=message.strip(),priority=priority if priority in {"Normal","Importante","Urgente"} else "Normal",created_by_user_id=ac.user.id if ac.user else None));db.commit()
    return RedirectResponse(f"/entregas/{delivery_id}?msg=aviso",status_code=303)


@app.post("/painel-entregas/aviso/{notice_id}/encerrar")
def encerrar_aviso_entrega(request: Request, notice_id: int):
    with SessionLocal() as db:
        cid,_=company_context(db,request);notice=db.get(DeliveryNotice,notice_id)
        if not notice or notice.company_id!=cid:return JSONResponse({"error":"não encontrado"},status_code=404)
        notice.active=False;notice.closed_at=datetime.utcnow();db.commit();delivery_id=notice.delivery_id
    return RedirectResponse(f"/entregas/{delivery_id}",status_code=303)


@app.get("/diagnostico", response_class=HTMLResponse)
def diagnostico(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        runs = db.scalars(select(SyncRun).where(SyncRun.company_id == cid).order_by(SyncRun.id.desc()).limit(100)).all()
        raw_counts = db.execute(select(RawRecord.source, RawRecord.module, func.count(RawRecord.id)).where(RawRecord.company_id == cid).group_by(RawRecord.source, RawRecord.module).order_by(RawRecord.source, RawRecord.module)).all()
        integrations = integration_public_view(db, cid)
    return render(request, "diagnostico.html", company=company, runs=runs, raw_counts=raw_counts,
                  erp_configured=integrations["erpflex"]["configured"], nf_configured=integrations["nfstock"]["configured"],
                  integrations=integrations, db_status=database_status(),
                  erpflex_engine=(os.getenv("ERPFLEX_ENGINE") or "go_v78"),
                  erpflex_bridge_exists=(Path(__file__).resolve().parent.parent / "bin" / ("erpflex_v78_bridge_windows.exe" if os.name == "nt" else "erpflex_v78_bridge")).exists())


PERMISSION_GROUPS = [
    ("Geral", [
        ("dashboard.view", "Início / indicadores", "Visualizar a página inicial e seus indicadores."),
        ("bi.view", "Acessar BI Gerencial", "Entrar no módulo de BI; as informações internas são controladas abaixo."),
    ]),
    ("BI — informações permitidas", BI_FINE_PERMISSIONS),
    ("Comercial e Financeiro", [
        ("cadastros.view", "Cadastros", "Consultar clientes, fornecedores, produtos e demais cadastros."),
        ("faturamento.view", "Faturamento — consultar", "Consultar NF-e de saída e DANFE."),
        ("faturamento.manage", "Faturamento — operar", "Atualizar/reprocessar itens e executar ações operacionais do faturamento."),
        ("financeiro.view", "Financeiro — consultar", "Consultar contas a receber, contas a pagar, despesas e boletos."),
        ("financeiro.manage", "Financeiro — operar", "Enriquecer títulos, configurar cobrança, gerar/enviar boletos e executar ações em lote."),
        ("compras.view", "Compras — consultar", "Consultar NF-e de entrada e detalhes de compras."),
        ("compras.manage", "Compras — operar", "Atualizar/reprocessar itens das compras."),
    ]),
    ("Logística", [
        ("logistica.view", "Consultar logística", "Visualizar entregas e ajustes logísticos."),
        ("logistica.edit", "Editar logística", "Alterar dados operacionais de logística."),
        ("roteirizar.view", "Consultar Roteirizador", "Visualizar classificação e roteirização."),
        ("roteirizar.manage", "Operar Roteirizador", "Classificar, vincular responsáveis e montar roteiros."),
        ("importar.manage", "Importação Excel", "Executar importação de contingência."),
        ("painel_entregas.view", "Painel de Entregas", "Consultar painel operacional de entregas."),
        ("painel_gerencial.view", "Painel Gerencial", "Consultar gestão e indicadores de logística."),
        ("relatorios.view", "Relatórios Gerenciais", "Consultar e imprimir relatórios de logística."),
        ("roteiros.view", "Consultar roteiros e custos", "Visualizar roteiros, custos e KM."),
        ("roteiros.manage", "Gerenciar roteiros e custos", "Criar, iniciar, finalizar e alterar roteiros/custos."),
        ("baixa.manage", "Baixa de entregas", "Executar baixa e reprogramação de entregas."),
        ("ocorrencias.view", "Consultar ocorrências", "Visualizar ocorrências de entrega."),
        ("ocorrencias.manage", "Resolver ocorrências", "Criar/alterar/resolver ocorrências."),
        ("responsaveis.view", "Consultar responsáveis", "Visualizar motoristas e transportadoras."),
        ("responsaveis.manage", "Gerenciar responsáveis", "Cadastrar/alterar responsáveis."),
        ("regras.manage", "Gerenciar regras de entrega", "Alterar regras automáticas de entrega."),
        ("parametros.manage", "Gerenciar parâmetros logísticos", "Alterar parâmetros gerais da logística."),
        ("frota.view", "Consultar frota", "Visualizar veículos, rodízio, manutenção e documentos dos motoristas."),
        ("frota.manage", "Gerenciar frota", "Cadastrar veículos, manutenções, rodízio e documentos dos motoristas."),
        ("motorista.portal", "Portal do motorista", "Acessar somente as próprias entregas, registrar início, conclusão, ocorrência, fotos e localização."),
    ]),
    ("Sistema", [
        ("sync.manage", "Sincronização e integrações", "Executar sincronizações e configurar integrações."),
        ("diagnostico.view", "Diagnóstico", "Consultar status técnico, API e banco."),
        ("api.read", "API interna — leitura", "Consumir endpoints internos de consulta."),
        ("ui.customize", "Personalizar interface", "Editar cores, textos e visibilidade de componentes."),
        ("admin.manage", "Controle de acesso", "Gerenciar usuários, perfis, empresas, filiais e permissões."),
    ]),
]
PERMISSION_CATALOG = [(perm, label) for _group, items in PERMISSION_GROUPS for perm, label, _description in items]
PERMISSION_DESCRIPTIONS = {perm: description for _group, items in PERMISSION_GROUPS for perm, _label, description in items}
PERMISSION_DEPENDENCIES = {
    **{perm: {"bi.view"} for perm, _label, _description in BI_FINE_PERMISSIONS},
    "faturamento.manage": {"faturamento.view"},
    "financeiro.manage": {"financeiro.view"},
    "compras.manage": {"compras.view"},
    "logistica.edit": {"logistica.view"},
    "roteirizar.manage": {"roteirizar.view", "logistica.view"},
    "roteiros.manage": {"roteiros.view", "logistica.view"},
    "baixa.manage": {"logistica.view"},
    "ocorrencias.manage": {"ocorrencias.view", "logistica.view"},
    "responsaveis.manage": {"responsaveis.view", "logistica.view"},
    "regras.manage": {"logistica.view"},
    "parametros.manage": {"logistica.view"},
    "frota.manage": {"frota.view", "logistica.view"},
    "importar.manage": {"logistica.view"},
}
PERMISSION_DEPENDENCIES["bi.prices"] = {"bi.view", "bi.overview"}


def _valid_hex_color(value: str, fallback: str) -> str:
    value = (value or "").strip()
    return value if re.fullmatch(r"#[0-9A-Fa-f]{6}", value) else fallback


@app.get("/aparencia", response_class=HTMLResponse)
def appearance_page(request: Request):
    with SessionLocal() as db:
        cid, company = company_context(db, request)
        theme_row = db.scalar(select(UIThemeSetting).where(UIThemeSetting.company_id == cid).limit(1))
        all_ui_rows = db.scalars(select(UILabelOverride).where(UILabelOverride.company_id == cid).order_by(UILabelOverride.original_text)).all()
        labels = [r for r in all_ui_rows if not (r.original_text or "").startswith(UI_HIDE_PREFIX)]
        hidden_controls = [r for r in all_ui_rows if (r.original_text or "").startswith(UI_HIDE_PREFIX) and r.active]
        theme = dict(DEFAULT_UI_THEME)
        if theme_row:
            for key in theme:
                theme[key] = getattr(theme_row, key) or theme[key]
        branding_row = db.get(LoginBrandingSetting, 1)
        login_form = dict(DEFAULT_LOGIN_BRANDING)
        if branding_row:
            for key in login_form:
                value = getattr(branding_row, key, None)
                if value is not None:
                    login_form[key] = value
    return render(request, "aparencia.html", company=company, theme_form=theme, labels=labels, hidden_controls=hidden_controls, ui_hide_prefix=UI_HIDE_PREFIX, login_form=login_form)


@app.post("/aparencia/tema")
async def appearance_theme_save(request: Request):
    form = await request.form()
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(UIThemeSetting).where(UIThemeSetting.company_id == cid).limit(1))
        if not row:
            row = UIThemeSetting(company_id=cid)
            db.add(row)
        for key, fallback in DEFAULT_UI_THEME.items():
            setattr(row, key, _valid_hex_color(str(form.get(key) or ""), fallback))
        db.flush()
        add_audit(db, ac, "TEMA_INTERFACE_ATUALIZADO", "ui_theme", row.id, "Cores da aplicação atualizadas")
        db.commit()
    return RedirectResponse("/aparencia?saved=theme", status_code=303)


def _image_to_data_url(upload: UploadFile | None, max_bytes: int = 2_500_000) -> str | None:
    if not upload or not upload.filename:
        return None
    content_type = (upload.content_type or "").lower()
    if content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Use imagem PNG, JPG ou WEBP.")
    data = upload.file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("A imagem deve ter no máximo 2,5 MB.")
    return f"data:{content_type};base64," + base64.b64encode(data).decode("ascii")


@app.post("/aparencia/login")
async def appearance_login_save(request: Request, title: str = Form(""), subtitle: str = Form(""), button_text: str = Form("Entrar"),
                                card_position: str = Form("center"), show_brand_mark: str = Form("0"),
                                remove_logo: str = Form("0"), remove_background: str = Form("0"),
                                logo: UploadFile | None = File(None), background: UploadFile | None = File(None)):
    position = card_position if card_position in {"left", "center", "right"} else "center"
    try:
        logo_data = _image_to_data_url(logo)
        background_data = _image_to_data_url(background)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    with SessionLocal() as db:
        ac = access_context(db, request)
        row = db.get(LoginBrandingSetting, 1)
        if not row:
            row = LoginBrandingSetting(id=1)
            db.add(row)
        row.title = (title.strip() or DEFAULT_LOGIN_BRANDING["title"])[:180]
        row.subtitle = (subtitle.strip() or DEFAULT_LOGIN_BRANDING["subtitle"])[:255]
        row.button_text = (button_text.strip() or "Entrar")[:80]
        row.card_position = position
        row.show_brand_mark = show_brand_mark == "1"
        if remove_logo == "1": row.logo_data = None
        elif logo_data: row.logo_data = logo_data
        if remove_background == "1": row.background_data = None
        elif background_data: row.background_data = background_data
        db.flush()
        add_audit(db, ac, "LOGIN_PERSONALIZADO", "login_branding", 1, f"Título={row.title}; posição={position}")
        db.commit()
    return RedirectResponse("/aparencia?saved=login", status_code=303)


@app.post("/aparencia/legenda")
async def appearance_label_save(request: Request):
    form = await request.form()
    original = str(form.get("original_text") or "").strip()[:255]
    custom = str(form.get("custom_text") or "").strip()[:255]
    if not original or not custom:
        return JSONResponse({"error": "Informe o texto original e a nova legenda."}, status_code=400)
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(UILabelOverride).where(UILabelOverride.company_id == cid, UILabelOverride.original_text == original).limit(1))
        if not row:
            row = UILabelOverride(company_id=cid, original_text=original, custom_text=custom, active=True)
            db.add(row)
        else:
            row.custom_text = custom
            row.active = True
        db.flush()
        add_audit(db, ac, "LEGENDA_INTERFACE_ATUALIZADA", "ui_label", row.id, f"{original} -> {custom}")
        db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "original": original, "custom": custom})
    return RedirectResponse("/aparencia?saved=label", status_code=303)


@app.post("/aparencia/controle")
async def appearance_control_visibility(request: Request):
    form = await request.form()
    control_key = str(form.get("control_key") or "").strip()[:220]
    control_label = str(form.get("control_label") or "Botão").strip()[:255]
    hidden = str(form.get("hidden") or "1").strip() == "1"
    if not control_key:
        return JSONResponse({"error": "Controle inválido."}, status_code=400)
    storage_key = UI_HIDE_PREFIX + control_key
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(UILabelOverride).where(
            UILabelOverride.company_id == cid, UILabelOverride.original_text == storage_key
        ).limit(1))
        if hidden:
            if not row:
                row = UILabelOverride(company_id=cid, original_text=storage_key, custom_text=control_label or "Botão", active=True)
                db.add(row)
            else:
                row.custom_text = control_label or row.custom_text or "Botão"
                row.active = True
            db.flush()
            add_audit(db, ac, "CONTROLE_INTERFACE_OCULTADO", "ui_control", row.id, f"{control_key} · {control_label}")
        elif row:
            row.active = False
            db.flush()
            add_audit(db, ac, "CONTROLE_INTERFACE_REEXIBIDO", "ui_control", row.id, f"{control_key} · {control_label}")
        db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "control_key": control_key, "hidden": hidden})
    return RedirectResponse("/aparencia?saved=control", status_code=303)


@app.post("/aparencia/legenda/{label_id}/excluir")
def appearance_label_delete(request: Request, label_id: int):
    with SessionLocal() as db:
        cid, _company = company_context(db, request)
        ac = access_context(db, request)
        row = db.scalar(select(UILabelOverride).where(UILabelOverride.id == label_id, UILabelOverride.company_id == cid).limit(1))
        if row:
            detail = row.original_text
            db.delete(row)
            add_audit(db, ac, "LEGENDA_INTERFACE_EXCLUIDA", "ui_label", label_id, detail)
            db.commit()
    return RedirectResponse("/aparencia", status_code=303)


@app.post("/contexto")
def trocar_contexto(request: Request, company_id: int = Form(...), branch_id: int = Form(0), next_url: str = Form("/")):
    with SessionLocal() as db:
        ac = access_context(db, request)
        allowed_companies = {c.id for c in ac.companies}
        if company_id not in allowed_companies:
            return JSONResponse({"error": "empresa não autorizada"}, status_code=403)
        request.session["company_id"] = company_id
        # Recalcula filiais após trocar empresa.
        ac2 = access_context(db, request)
        allowed_branches = {b.id for b in ac2.branches}
        if branch_id and branch_id in allowed_branches:
            request.session["branch_id"] = branch_id
        elif ac2.branches:
            request.session["branch_id"] = ac2.branches[0].id
        add_audit(db, ac2, "CONTEXTO_ALTERADO", "company", company_id, f"Filial {request.session.get('branch_id')}")
        db.commit()
    return RedirectResponse(next_url if next_url.startswith("/") else "/", status_code=303)


@app.get("/administracao", response_class=HTMLResponse)
def administracao(request: Request):
    with SessionLocal() as db:
        ac = access_context(db, request)
        allowed_company_ids = {c.id for c in ac.companies}
        companies = db.scalars(select(Company).where(Company.id.in_(allowed_company_ids)).order_by(Company.name)).all()
        branches = db.execute(select(Branch, Company).join(Company, Branch.company_id == Company.id)
                              .where(Company.id.in_(allowed_company_ids)).order_by(Company.name, Branch.name)).all()
        profiles = db.scalars(select(AccessProfile).where(AccessProfile.active.is_(True)).order_by(AccessProfile.name)).all()
        profile_permissions = {p.id: set(db.scalars(select(ProfilePermission.permission).where(ProfilePermission.profile_id == p.id)).all()) for p in profiles}
        bootstrap_mode = not auth_configured(db)
        assignable_profiles = list(profiles) if (bootstrap_mode or (ac.user and ac.user.is_superuser)) else [p for p in profiles if "*" not in profile_permissions.get(p.id, set())]
        if ac.user and ac.user.is_superuser:
            users = db.scalars(select(AppUser).order_by(AppUser.username)).all()
        else:
            users = db.scalars(select(AppUser).join(UserCompanyAccess, UserCompanyAccess.user_id == AppUser.id)
                               .where(UserCompanyAccess.company_id.in_(allowed_company_ids)).distinct().order_by(AppUser.username)).all()
        user_access = {}
        user_branches = {}
        for u in users:
            user_access[u.id] = db.execute(
                select(UserCompanyAccess, Company, AccessProfile)
                .join(Company, UserCompanyAccess.company_id == Company.id)
                .join(AccessProfile, UserCompanyAccess.profile_id == AccessProfile.id)
                .where(UserCompanyAccess.user_id == u.id, UserCompanyAccess.company_id.in_(allowed_company_ids))
            ).all()
            user_branches[u.id] = db.execute(
                select(UserBranchAccess, Branch).join(Branch, UserBranchAccess.branch_id == Branch.id)
                .where(UserBranchAccess.user_id == u.id, UserBranchAccess.active.is_(True), Branch.company_id.in_(allowed_company_ids))
            ).all()
        override_rows = db.scalars(select(UserPermissionOverride).where(UserPermissionOverride.company_id.in_(allowed_company_ids))).all()
        user_bi_overrides = {}
        for row in override_rows:
            by_company = user_bi_overrides.setdefault(row.user_id, {})
            bucket = by_company.setdefault(row.company_id, {"ALLOW": set(), "DENY": set()})
            effect = str(row.effect or "DENY").upper()
            if effect not in bucket: effect = "DENY"
            bucket[effect].add(row.permission)
        audit = db.execute(select(AuditLog, AppUser).outerjoin(AppUser, AuditLog.user_id == AppUser.id)
                           .where(AuditLog.company_id.in_(allowed_company_ids)).order_by(AuditLog.id.desc()).limit(80)).all()
        effective_access = {}
        for u in users:
            rows = []
            for access_row, company_row, profile_row in user_access.get(u.id, []):
                perms = {"*"} if u.is_superuser else set(profile_permissions.get(profile_row.id, set()))
                if not u.is_superuser:
                    ov = user_bi_overrides.get(u.id, {}).get(company_row.id, {"ALLOW": set(), "DENY": set()})
                    perms.update(ov["ALLOW"])
                    perms.difference_update(ov["DENY"])
                rows.append({
                    "company": company_row, "profile": profile_row, "active": access_row.active,
                    "permissions": perms,
                    "modules": {
                        "inicio": "*" in perms or "dashboard.view" in perms,
                        "bi": "*" in perms or "bi.view" in perms,
                        "faturamento": "*" in perms or "faturamento.view" in perms,
                        "financeiro": "*" in perms or "financeiro.view" in perms,
                        "compras": "*" in perms or "compras.view" in perms,
                        "logistica": "*" in perms or any(p in perms for p in ["logistica.view","roteirizar.view","roteiros.view","painel_entregas.view","painel_gerencial.view","relatorios.view","ocorrencias.view","responsaveis.view"]),
                        "cadastros": "*" in perms or "cadastros.view" in perms,
                        "sistema": "*" in perms or any(p in perms for p in ["sync.manage","diagnostico.view","ui.customize","admin.manage"]),
                    }
                })
            effective_access[u.id] = rows
    return render(request, "administracao.html", companies=companies, branches=branches, profiles=profiles,
                  profile_permissions=profile_permissions, profiles_assignable=assignable_profiles, users=users, user_access=user_access, user_branches=user_branches,
                  permission_catalog=PERMISSION_CATALOG, permission_groups=PERMISSION_GROUPS, permission_descriptions=PERMISSION_DESCRIPTIONS,
                  bi_fine_permissions=BI_FINE_PERMISSIONS, user_bi_overrides=user_bi_overrides,
                  effective_access=effective_access, audit=audit)


@app.post("/administracao/empresa")
def admin_empresa(request: Request, name: str = Form(...), trade_name: str = Form(""), cnpj: str = Form("")):
    clean = name.strip()
    if not clean:
        return JSONResponse({"error": "nome obrigatório"}, status_code=400)
    with SessionLocal() as db:
        ac = access_context(db, request)
        if not ac.user or not ac.user.is_superuser:
            return JSONResponse({"error": "somente superusuário pode criar empresas"}, status_code=403)
        company = Company(name=clean, trade_name=trade_name.strip() or None, cnpj="".join(ch for ch in cnpj if ch.isdigit()) or None)
        db.add(company); db.flush()
        branch = Branch(company_id=company.id, name="Matriz", code="MATRIZ", cnpj=company.cnpj)
        db.add(branch); db.flush()
        default_regions = [
            ("Outras Regiões", 10), ("COLETA", 20), ("A Classificar", 30), ("Zona Oeste", 40),
            ("Centro", 50), ("Zona Sul", 60), ("Osasco / Barueri", 70), ("Zona Norte", 80),
            ("Zona Leste", 90), ("ABC Paulista", 100), ("Guarulhos", 110), ("Alto Tietê", 120),
            ("Interior SP", 130), ("Litoral SP", 140),
        ]
        for region_name, order in default_regions:
            db.add(Region(company_id=company.id, name=region_name, sort_order=order))
        db.add(BoxType(company_id=company.id, name="Papelão", sort_order=10))
        db.add(BoxType(company_id=company.id, name="Caixa Vermelha", sort_order=20))
        db.add(Responsible(company_id=company.id, name="COLETA", kind="COLETA", active=True))
        if ac.user:
            admin_profile = db.scalar(select(AccessProfile).where(AccessProfile.name == "Administrador").limit(1))
            db.add(UserCompanyAccess(user_id=ac.user.id, company_id=company.id, profile_id=admin_profile.id))
            db.add(UserBranchAccess(user_id=ac.user.id, branch_id=branch.id))
        add_audit(db, ac, "EMPRESA_CRIADA", "company", company.id, clean)
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.post("/administracao/filial")
def admin_filial(request: Request, company_id: int = Form(...), name: str = Form(...), code: str = Form(""), cnpj: str = Form("")):
    with SessionLocal() as db:
        ac = access_context(db, request)
        company = db.get(Company, company_id)
        if company_id not in {c.id for c in ac.companies}:
            return JSONResponse({"error": "empresa não autorizada"}, status_code=403)
        if not company or not name.strip():
            return JSONResponse({"error": "dados inválidos"}, status_code=400)
        branch = Branch(company_id=company_id, name=name.strip(), code=code.strip() or None, cnpj="".join(ch for ch in cnpj if ch.isdigit()) or None)
        db.add(branch); db.flush()
        if ac.user and ac.user.is_superuser:
            db.add(UserBranchAccess(user_id=ac.user.id, branch_id=branch.id))
        add_audit(db, ac, "FILIAL_CRIADA", "branch", branch.id, f"{company.name} / {branch.name}")
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.post("/administracao/perfil")
def admin_perfil(request: Request, name: str = Form(...), description: str = Form(""), permissions: list[str] = Form([])):
    valid = {p for p, _ in PERMISSION_CATALOG}
    chosen_set = {p for p in permissions if p in valid}
    for permission in list(chosen_set):
        chosen_set.update(PERMISSION_DEPENDENCIES.get(permission, set()))
    chosen = sorted(chosen_set)
    with SessionLocal() as db:
        ac = access_context(db, request)
        profile = db.scalar(select(AccessProfile).where(func.lower(AccessProfile.name) == name.strip().lower()).limit(1))
        if not profile:
            profile = AccessProfile(name=name.strip(), description=description.strip() or None, system=False)
            db.add(profile); db.flush()
        elif profile.system:
            return JSONResponse({"error": "perfil de sistema não pode ser sobrescrito por este formulário"}, status_code=400)
        else:
            profile.description = description.strip() or None
            db.query(ProfilePermission).filter(ProfilePermission.profile_id == profile.id).delete(synchronize_session=False)
        for perm in chosen:
            db.add(ProfilePermission(profile_id=profile.id, permission=perm))
        add_audit(db, ac, "PERFIL_SALVO", "profile", profile.id, profile.name)
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


def _profile_has_full_access(db, profile_id: int) -> bool:
    return db.scalar(select(ProfilePermission.id).where(
        ProfilePermission.profile_id == profile_id, ProfilePermission.permission == "*"
    ).limit(1)) is not None


@app.post("/administracao/usuario")
def admin_usuario(request: Request, username: str = Form(...), name: str = Form(""), email: str = Form(""),
                  password: str = Form(...), company_id: int = Form(...), profile_id: int = Form(...), branch_ids: list[int] = Form([])):
    if not username.strip() or len(password) < 6:
        return JSONResponse({"error": "usuário obrigatório e senha com pelo menos 6 caracteres"}, status_code=400)
    with SessionLocal() as db:
        ac = access_context(db, request)
        if db.scalar(select(AppUser).where(func.lower(AppUser.username) == username.strip().lower()).limit(1)):
            return JSONResponse({"error": "usuário já existe"}, status_code=400)
        profile = db.get(AccessProfile, profile_id); company = db.get(Company, company_id)
        if company_id not in {c.id for c in ac.companies}:
            return JSONResponse({"error": "empresa não autorizada"}, status_code=403)
        if not profile or not company:
            return JSONResponse({"error": "empresa/perfil inválido"}, status_code=400)
        if _profile_has_full_access(db, profile.id) and auth_configured(db) and not (ac.user and ac.user.is_superuser):
            return JSONResponse({"error": "somente superusuário pode atribuir perfil de acesso total"}, status_code=403)
        user = AppUser(username=username.strip(), name=name.strip() or username.strip(), email=email.strip() or None, password_hash=hash_password(password))
        db.add(user); db.flush()
        db.add(UserCompanyAccess(user_id=user.id, company_id=company_id, profile_id=profile_id))
        allowed_branches = db.scalars(select(Branch).where(Branch.company_id == company_id, Branch.id.in_(branch_ids))).all() if branch_ids else []
        if not allowed_branches:
            first = db.scalar(select(Branch).where(Branch.company_id == company_id, Branch.active.is_(True)).order_by(Branch.id).limit(1))
            allowed_branches = [first] if first else []
        for branch in allowed_branches:
            db.add(UserBranchAccess(user_id=user.id, branch_id=branch.id))
        add_audit(db, ac, "USUARIO_CRIADO", "user", user.id, user.username)
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.post("/administracao/usuario/{user_id}/acesso")
def admin_usuario_acesso(request: Request, user_id: int, company_id: int = Form(...), profile_id: int = Form(...), branch_ids: list[int] = Form([])):
    with SessionLocal() as db:
        ac = access_context(db, request)
        user = db.get(AppUser, user_id); profile = db.get(AccessProfile, profile_id); company = db.get(Company, company_id)
        if company_id not in {c.id for c in ac.companies}:
            return JSONResponse({"error": "empresa não autorizada"}, status_code=403)
        if not user or not profile or not company:
            return JSONResponse({"error": "dados inválidos"}, status_code=400)
        if user.is_superuser and not (ac.user and ac.user.is_superuser):
            return JSONResponse({"error": "somente superusuário pode alterar acesso de outro superusuário"}, status_code=403)
        if ac.user and ac.user.id == user_id and not ac.user.is_superuser:
            return JSONResponse({"error": "não é permitido alterar o próprio perfil de acesso"}, status_code=400)
        if _profile_has_full_access(db, profile.id) and not (ac.user and ac.user.is_superuser):
            return JSONResponse({"error": "somente superusuário pode atribuir perfil de acesso total"}, status_code=403)
        access = db.scalar(select(UserCompanyAccess).where(UserCompanyAccess.user_id == user_id, UserCompanyAccess.company_id == company_id).limit(1))
        if not access:
            db.add(UserCompanyAccess(user_id=user_id, company_id=company_id, profile_id=profile_id))
        else:
            access.profile_id = profile_id; access.active = True
        valid = set(db.scalars(select(Branch.id).where(Branch.company_id == company_id, Branch.id.in_(branch_ids))).all()) if branch_ids else set()
        existing = db.scalars(select(UserBranchAccess).join(Branch, UserBranchAccess.branch_id == Branch.id).where(UserBranchAccess.user_id == user_id, Branch.company_id == company_id)).all()
        for ba in existing:
            ba.active = ba.branch_id in valid
        existing_ids = {ba.branch_id for ba in existing}
        for bid in valid - existing_ids:
            db.add(UserBranchAccess(user_id=user_id, branch_id=bid, active=True))
        add_audit(db, ac, "ACESSO_USUARIO_ATUALIZADO", "user", user_id, f"empresa={company_id}; perfil={profile.name}")
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.post("/administracao/usuario/{user_id}/permissoes-bi")
def admin_usuario_permissoes_bi(request: Request, user_id: int, company_id: int = Form(...),
                                allow_permissions: list[str] = Form([]), deny_permissions: list[str] = Form([])):
    valid = {perm for perm, _label, _description in BI_FINE_PERMISSIONS}
    allow = {p for p in allow_permissions if p in valid}
    deny = {p for p in deny_permissions if p in valid}
    allow -= deny  # bloqueio individual sempre prevalece
    if "bi.prices" in allow and "bi.overview" not in deny:
        allow.add("bi.overview")
    with SessionLocal() as db:
        ac = access_context(db, request)
        if company_id not in {c.id for c in ac.companies}:
            return JSONResponse({"error": "empresa não autorizada"}, status_code=403)
        user = db.get(AppUser, user_id)
        access = db.scalar(select(UserCompanyAccess).where(
            UserCompanyAccess.user_id == user_id, UserCompanyAccess.company_id == company_id
        ).limit(1))
        if not user or not access:
            return JSONResponse({"error": "usuário/acesso não encontrado"}, status_code=404)
        if user.is_superuser:
            return JSONResponse({"error": "superusuário não aceita restrições individuais"}, status_code=400)
        if ac.user and ac.user.id == user_id and not ac.user.is_superuser:
            return JSONResponse({"error": "não é permitido alterar as próprias exceções de BI"}, status_code=400)
        if not (ac.user and ac.user.is_superuser):
            # Um administrador delegado não pode liberar algo que ele próprio não enxerga.
            allow = {p for p in allow if can(ac, p)}
        existing = db.scalars(select(UserPermissionOverride).where(
            UserPermissionOverride.user_id == user_id, UserPermissionOverride.company_id == company_id,
            UserPermissionOverride.permission.in_(valid)
        )).all()
        for row in existing:
            db.delete(row)
        for permission in sorted(allow):
            db.add(UserPermissionOverride(user_id=user_id, company_id=company_id, permission=permission, effect="ALLOW"))
        for permission in sorted(deny):
            db.add(UserPermissionOverride(user_id=user_id, company_id=company_id, permission=permission, effect="DENY"))
        add_audit(db, ac, "EXCECOES_BI_USUARIO", "user", user_id,
                  f"empresa={company_id}; liberar={','.join(sorted(allow)) or '-'}; bloquear={','.join(sorted(deny)) or '-'}")
        db.commit()
    return RedirectResponse("/administracao#usuarios", status_code=303)


@app.post("/administracao/usuario/{user_id}/toggle")
def admin_usuario_toggle(request: Request, user_id: int):
    with SessionLocal() as db:
        ac = access_context(db, request)
        user = db.get(AppUser, user_id)
        if not user:
            return JSONResponse({"error": "usuário não encontrado"}, status_code=404)
        if user.is_superuser and not (ac.user and ac.user.is_superuser):
            return JSONResponse({"error": "somente superusuário pode alterar outro superusuário"}, status_code=403)
        if not (ac.user and ac.user.is_superuser):
            allowed_ids = {c.id for c in ac.companies}
            visible = db.scalar(select(UserCompanyAccess.id).where(UserCompanyAccess.user_id == user_id, UserCompanyAccess.company_id.in_(allowed_ids)).limit(1))
            if not visible:
                return JSONResponse({"error": "usuário não autorizado"}, status_code=403)
        if ac.user and ac.user.id == user.id:
            return JSONResponse({"error": "não é permitido desativar o próprio usuário"}, status_code=400)
        user.active = not user.active
        add_audit(db, ac, "USUARIO_STATUS", "user", user.id, f"ativo={user.active}")
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.post("/administracao/usuario/{user_id}/senha")
def admin_usuario_senha(request: Request, user_id: int, new_password: str = Form(...)):
    if len(new_password) < 6:
        return JSONResponse({"error": "a senha deve ter pelo menos 6 caracteres"}, status_code=400)
    with SessionLocal() as db:
        ac = access_context(db, request)
        user = db.get(AppUser, user_id)
        if not user:
            return JSONResponse({"error": "usuário não encontrado"}, status_code=404)
        if user.is_superuser and not (ac.user and ac.user.is_superuser):
            return JSONResponse({"error": "somente superusuário pode redefinir senha de outro superusuário"}, status_code=403)
        if not (ac.user and ac.user.is_superuser):
            allowed_ids = {c.id for c in ac.companies}
            visible = db.scalar(select(UserCompanyAccess.id).where(UserCompanyAccess.user_id == user_id, UserCompanyAccess.company_id.in_(allowed_ids)).limit(1))
            if not visible:
                return JSONResponse({"error": "usuário não autorizado"}, status_code=403)
        user.password_hash = hash_password(new_password)
        add_audit(db, ac, "SENHA_REDEFINIDA", "user", user.id, user.username)
        db.commit()
    return RedirectResponse("/administracao", status_code=303)


@app.get("/minha-conta", response_class=HTMLResponse)
def minha_conta(request: Request):
    with SessionLocal() as db:
        ac = access_context(db, request)
    return render(request, "minha_conta.html", account=ac.user)


@app.post("/minha-conta/senha")
def minha_conta_senha(request: Request, current_password: str = Form(...), new_password: str = Form(...), confirm_password: str = Form(...)):
    if new_password != confirm_password or len(new_password) < 6:
        return RedirectResponse("/minha-conta?erro=senha", status_code=303)
    with SessionLocal() as db:
        ac = access_context(db, request)
        user = db.get(AppUser, ac.user.id) if ac.user else None
        if not user or not verify_password(current_password, user.password_hash):
            return RedirectResponse("/minha-conta?erro=atual", status_code=303)
        user.password_hash = hash_password(new_password)
        add_audit(db, ac, "SENHA_ALTERADA", "user", user.id, user.username)
        db.commit()
    return RedirectResponse("/minha-conta?ok=1", status_code=303)


@app.get("/api/v1/context")
def api_context(request: Request):
    with SessionLocal() as db:
        ac = access_context(db, request)
        return {
            "user": {"id": ac.user.id, "username": ac.user.username, "name": ac.user.name} if ac.user else None,
            "company": {"id": ac.company.id, "name": ac.company.name, "trade_name": ac.company.trade_name, "cnpj": ac.company.cnpj},
            "branch": {"id": ac.branch.id, "name": ac.branch.name, "code": ac.branch.code, "cnpj": ac.branch.cnpj} if ac.branch else None,
            "profile": ac.profile.name if ac.profile else ("Administrador" if ac.user and ac.user.is_superuser else None),
            "permissions": sorted(ac.permissions),
        }


@app.get("/api/v1/faturamento")
def api_faturamento(request: Request, limit: int = 100):
    limit = max(1, min(500, limit))
    with SessionLocal() as db:
        cid, _ = company_context(db, request)
        rows = db.execute(select(SalesInvoice, Partner).outerjoin(Partner, SalesInvoice.customer_id == Partner.id)
                          .where(SalesInvoice.company_id == cid).order_by(SalesInvoice.id.desc()).limit(limit)).all()
        return {"items": [{"id": n.id, "nf": n.number, "chave": n.access_key, "cliente": p.name if p else None,
                            "emissao": n.issue_date, "valor": n.total, "transportadora": n.carrier, "volumes": n.volumes} for n, p in rows]}


@app.get("/api/v1/compras")
def api_compras(request: Request, limit: int = 100):
    limit = max(1, min(500, limit))
    with SessionLocal() as db:
        cid, _ = company_context(db, request)
        rows = db.execute(select(PurchaseInvoice, Partner).outerjoin(Partner, PurchaseInvoice.supplier_id == Partner.id)
                          .where(PurchaseInvoice.company_id == cid).order_by(PurchaseInvoice.id.desc()).limit(limit)).all()
        return {"items": [{"id": n.id, "nf": n.number, "chave": n.access_key, "fornecedor": p.name if p else None,
                            "emissao": n.issue_date, "valor_erpflex": n.total_erpflex, "valor_nfstock": n.total_nfstock,
                            "conciliacao": n.reconciliation_status} for n, p in rows]}


@app.get("/api/v1/entregas")
def api_entregas(request: Request, status: str = "", limit: int = 200):
    limit = max(1, min(500, limit))
    with SessionLocal() as db:
        cid, _ = company_context(db, request)
        rows = _delivery_rows(db, cid, status=status, limit=limit)
        return {"items": [{"id": d.id, "nf": n.number, "cliente": p.name if p else None, "regiao": d.region,
                            "responsavel": r.name if r else d.responsible, "status": d.status, "volumes": d.volumes or n.volumes,
                            "valor_nf": n.total} for d, n, p, _a, r in rows]}
