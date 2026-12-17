"""
Trivo CAPI — Servidor multi-tenant de rastreamento
Recebe eventos do GTM e reenvia para Meta CAPI e/ou Google Ads.

Cada cliente pode ter Meta, Google, ou ambos.
Um único servidor atende todos os clientes da Trivo.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PROVIDERS SUPORTADOS

Meta (CAPI):
  pixel_id + meta_token → envia via Meta Conversions API

Google Ads (Enhanced Conversions):
  google_ads_id + google_conv_id → sobe conversão via API
  Usa credenciais globais do Render (GOOGLE_*) ou por-cliente.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CLIENTES_JSON — campos por cenário

Só Meta:
  {"id":"wmb","pixel_id":"123","meta_token":"abc"}

Só Google:
  {"id":"ortoclub","google_ads_id":"6742417809","google_conv_id":"987654321"}

Meta + Google:
  {"id":"cliente","pixel_id":"123","meta_token":"abc",
   "google_ads_id":"456","google_conv_id":"987654321"}

CRM adicional (opcional):
  kommo_token + kommo_subdominio → Kommo
  bolten_api_key                 → Bolten

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
VARIÁVEIS DE AMBIENTE DO RENDER

CLIENTS_JSON              — lista de clientes (JSON)
GOOGLE_CLIENT_ID          — OAuth do Google Ads (global)
GOOGLE_CLIENT_SECRET      — OAuth do Google Ads (global)
GOOGLE_REFRESH_TOKEN      — OAuth do Google Ads (global)
GOOGLE_DEVELOPER_TOKEN    — developer token Google Ads
GOOGLE_MCC_ID             — MCC gerenciadora (ex: 5061973846)
GOOGLE_ADS_API_VERSION    — versão da API (padrão: v21)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CAMADA CRM (desativada por padrão)
Quando um cliente tiver Kommo ou Bolten:
  1. Descomentar a rota /webhook/{client_id}/kommo (ou /bolten)
  2. Adicionar variáveis CRM do cliente no CLIENTS_JSON
  3. Apontar webhook do CRM para essa rota
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import re
import json
import time
import hashlib
import logging
import httpx
from datetime import datetime, timezone
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="Trivo CAPI", version="2.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

GOOGLE_ADS_API_VERSION = os.environ.get("GOOGLE_ADS_API_VERSION", "v21")
GTM_ACCOUNT_ID = os.environ.get("GTM_ACCOUNT_ID", "6378805007")
GA4_ACCOUNT_ID = os.environ.get("GA4_ACCOUNT_ID", "410776453")
ONBOARDING_KEY = os.environ.get("TRIVO_ONBOARDING_KEY", "")
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")
ONBOARDING_USER = os.environ.get("ONBOARDING_USER", "")
ONBOARDING_PASS = os.environ.get("ONBOARDING_PASS", "")
INVITE_CODE     = os.environ.get("INVITE_CODE", "")

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def load_clients() -> dict:
    raw = os.environ.get("CLIENTS_JSON", "[]")
    try:
        clients_list = json.loads(raw)
        return {c["id"]: c for c in clients_list}
    except Exception as e:
        logger.error(f"Erro ao carregar CLIENTS_JSON: {e}")
        return {}


def hash_value(value: str) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.strip().lower().encode()).hexdigest()


def normalize_phone(phone: str) -> str:
    digits = "".join(filter(str.isdigit, phone))
    if len(digits) in (10, 11) and not digits.startswith("55"):
        digits = "55" + digits
    return "+" + digits if not digits.startswith("+") else digits


async def get_google_access_token(client: dict) -> str | None:
    """Obtém access_token via refresh_token. Usa credenciais por-cliente ou globais."""
    client_id = client.get("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID", "")
    client_secret = client.get("google_client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET", "")
    refresh_token = client.get("google_refresh_token") or os.environ.get("GOOGLE_REFRESH_TOKEN", "")

    if not all([client_id, client_secret, refresh_token]):
        return None

    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    if resp.status_code == 200:
        return resp.json().get("access_token")
    logger.error(f"Erro ao obter access_token Google: {resp.text}")
    return None


async def enviar_google_ads(client: dict, body: dict) -> dict:
    """
    Envia conversão para Google Ads API via uploadClickConversions.
    Requer: google_ads_id, google_conv_id (ID numérico da conversão).
    Opcional: gclid no body (para atribuição por clique).
    """
    google_ads_id = client.get("google_ads_id", "").replace("-", "")
    conv_id = client.get("google_conv_id", "")
    developer_token = os.environ.get("GOOGLE_DEVELOPER_TOKEN", "")
    mcc_id = client.get("google_mcc_id") or os.environ.get("GOOGLE_MCC_ID", "")

    if not google_ads_id or not conv_id:
        return {"status": "skip", "motivo": "google_ads_id ou google_conv_id ausentes"}

    if not developer_token:
        return {"status": "skip", "motivo": "GOOGLE_DEVELOPER_TOKEN não configurado"}

    access_token = await get_google_access_token(client)
    if not access_token:
        return {"status": "skip", "motivo": "credenciais Google OAuth não configuradas"}

    gclid = body.get("gclid", "")
    email = body.get("email", "")
    phone = body.get("phone", "")
    value = body.get("value", 0)
    currency = body.get("currency", "BRL")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")

    conversion = {
        "conversionAction": f"customers/{google_ads_id}/conversionActions/{conv_id}",
        "conversionDateTime": now,
        "conversionValue": float(value) if value else 0.0,
        "currencyCode": currency,
    }

    if gclid:
        conversion["gclid"] = gclid

    # Enhanced Conversions: hash email/phone se disponíveis
    user_identifiers = []
    if email:
        user_identifiers.append({"hashedEmail": hash_value(email)})
    if phone:
        user_identifiers.append({"hashedPhoneNumber": hash_value(normalize_phone(phone))})
    if user_identifiers:
        conversion["userIdentifiers"] = user_identifiers

    payload = {"conversions": [conversion], "partialFailure": True}

    url = f"https://googleads.googleapis.com/{GOOGLE_ADS_API_VERSION}/customers/{google_ads_id}:uploadClickConversions"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "developer-token": developer_token,
        "Content-Type": "application/json",
    }
    if mcc_id:
        headers["login-customer-id"] = str(mcc_id)

    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(url, json=payload, headers=headers)

    if resp.status_code == 200:
        return {"status": "ok"}
    else:
        return {"status": "erro", "detalhe": resp.text[:300]}


# ─────────────────────────────────────────────
# Onboarding — cria GTM + GA4 para novo cliente
# ─────────────────────────────────────────────

def _slug(nome: str) -> str:
    s = nome.lower()
    for src, dst in [("áàãâä","a"),("éèêë","e"),("íìîï","i"),("óòõôö","o"),("úùûü","u"),("ç","c")]:
        for c in src:
            s = s.replace(c, dst)
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


async def _gtm_access_token() -> str:
    token = await get_google_access_token({})
    if not token:
        raise HTTPException(status_code=500, detail="Falha ao obter credenciais Google (GTM/GA4)")
    return token


async def _criar_gtm_container(token: str, nome: str, url: str, account_id: str) -> dict:
    domain = re.sub(r"https?://", "", url).rstrip("/")
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.post(
            f"https://tagmanager.googleapis.com/tagmanager/v2/accounts/{account_id}/containers",
            json={"name": nome, "usageContext": ["WEB"], "domainName": [domain]},
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
    r.raise_for_status()
    c = r.json()
    return {"container_id": c["containerId"], "public_id": c["publicId"]}


async def _criar_ga4(token: str, nome: str, url: str, account_id: str) -> dict:
    domain = re.sub(r"https?://", "", url).rstrip("/")
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.post(
            "https://analyticsadmin.googleapis.com/v1beta/properties",
            json={"parent": f"accounts/{account_id}", "displayName": nome,
                  "timeZone": "America/Sao_Paulo", "currencyCode": "BRL", "industryCategory": "OTHER"},
            headers=h,
        )
        r.raise_for_status()
        property_id = r.json()["name"].split("/")[-1]
        r2 = await http.post(
            f"https://analyticsadmin.googleapis.com/v1beta/properties/{property_id}/dataStreams",
            json={"type": "WEB_DATA_STREAM", "displayName": f"{nome} — Web",
                  "webStreamData": {"defaultUri": f"https://{domain}"}},
            headers=h,
        )
        r2.raise_for_status()
        measurement_id = r2.json().get("webStreamData", {}).get("measurementId", "")
    return {"property_id": property_id, "measurement_id": measurement_id}


async def _criar_gtm_entities(token: str, account_id: str, container_id: str,
                               client_id: str, pixel_id: str, google_ads_tag: str,
                               label: str, measurement_id: str) -> str:
    """Cria workspace + todas as variáveis, acionadores e tags. Retorna workspace_id."""
    base = f"https://tagmanager.googleapis.com/tagmanager/v2/accounts/{account_id}/containers/{container_id}"
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=30) as http:

        # Detecta o workspace: tenta "1" (Default), depois lista, depois cria.
        ws_check = await http.get(f"{base}/workspaces/1", headers=h)
        if ws_check.status_code == 200:
            ws_id = "1"
            logger.info("[gtm] usando workspace 1 (Default)")
        else:
            ws_list = await http.get(f"{base}/workspaces", headers=h)
            logger.info(f"[gtm] workspaces list status={ws_list.status_code} body={ws_list.text[:200]}")
            workspaces = ws_list.json().get("workspace", []) if ws_list.status_code == 200 else []
            if workspaces:
                ws_id = workspaces[0]["workspaceId"]
                logger.info(f"[gtm] usando workspace listado id={ws_id}")
            else:
                ws_create = await http.post(f"{base}/workspaces",
                                            json={"name": "Default Workspace"},
                                            headers=h)
                logger.info(f"[gtm] workspace create status={ws_create.status_code} body={ws_create.text[:200]}")
                if ws_create.status_code in (200, 201):
                    ws_id = ws_create.json()["workspaceId"]
                else:
                    raise ValueError(f"Não foi possível obter workspace: check={ws_check.status_code} create={ws_create.status_code} {ws_create.text[:120]}")
        wb = f"{base}/workspaces/{ws_id}"
        logger.info(f"[gtm] workspace_id={ws_id} wb={wb}")

        # Built-in variables
        biv_types = ["CLICK_URL", "CLICK_TEXT", "CLICK_ELEMENT", "CLICK_CLASSES", "CLICK_ID", "CLICK_TARGET"]
        await http.post(wb + "/built_in_variables?" + "&".join(f"type={t}" for t in biv_types), headers=h)

        async def cv(body):
            r = await http.post(f"{wb}/variables", json=body, headers=h)
            if r.status_code not in (200, 201):
                logger.warning(f"variável '{body.get('name')}' retornou {r.status_code}: {r.text[:120]}")

        # Custom variables — Meta
        if pixel_id:
            await cv({"name": "Meta - Pixel ID", "type": "c",
                      "parameter": [{"type": "template", "key": "value", "value": pixel_id}]})
            await cv({"name": "Event ID", "type": "jsm",
                      "parameter": [{"type": "template", "key": "javascript",
                                     "value": "function(){var t=Math.round(Date.now()/500);if(window._meid_t!==t){window._meid_t=t;window._meid=Math.random().toString(36).slice(2)+Date.now().toString(36);}return window._meid;}"}]})
            await cv({"name": "Cookie - _fbc", "type": "k",
                      "parameter": [{"type": "template", "key": "name", "value": "_fbc"},
                                    {"type": "boolean", "key": "decodeCookie", "value": "false"}]})
            await cv({"name": "Cookie - _fbp", "type": "k",
                      "parameter": [{"type": "template", "key": "name", "value": "_fbp"},
                                    {"type": "boolean", "key": "decodeCookie", "value": "false"}]})
            await cv({"name": "Trivo CAPI - Client ID", "type": "c",
                      "parameter": [{"type": "template", "key": "value", "value": client_id}]})
            await cv({"name": "Trivo CAPI - URL", "type": "c",
                      "parameter": [{"type": "template", "key": "value", "value": "https://trivo-capi.onrender.com"}]})

        # Custom variables — Google
        if google_ads_tag:
            await cv({"name": "Google Ads - Tag ID", "type": "c",
                      "parameter": [{"type": "template", "key": "value", "value": google_ads_tag}]})
            if label:
                await cv({"name": "Google Ads - Label Botão", "type": "c",
                          "parameter": [{"type": "template", "key": "value", "value": label}]})
        if measurement_id:
            await cv({"name": "GA4 - Measurement ID", "type": "c",
                      "parameter": [{"type": "template", "key": "value", "value": measurement_id}]})

        # Triggers
        def _trigger_ok(r, name):
            if r.status_code not in (200, 201):
                raise ValueError(f"Trigger '{name}' falhou {r.status_code}: {r.text[:150]}")
            return r.json()["triggerId"]

        pv = await http.post(f"{wb}/triggers",
                             json={"name": "All Pages", "type": "PAGEVIEW"}, headers=h)
        pv_id = _trigger_ok(pv, "All Pages")

        wa = await http.post(f"{wb}/triggers", json={
            "name": "Clique - Botão WhatsApp", "type": "LINK_CLICK",
            "parameter": [
                {"type": "boolean", "key": "waitForTags", "value": "true"},
                {"type": "template", "key": "waitForTagsTimeout", "value": "2000"},
                {"type": "boolean", "key": "checkValidation", "value": "false"},
            ],
            "filter": [{"type": "contains", "parameter": [
                {"type": "template", "key": "arg0", "value": "{{Click URL}}"},
                {"type": "template", "key": "arg1", "value": "wa.me"},
            ]}],
        }, headers=h)
        wa_id = _trigger_ok(wa, "Link Click WA")

        join_chat = await http.post(f"{wb}/triggers", json={
            "name": "Evento personalizado - JoinChat",
            "type": "customEvent",
            "customEventFilter": [{
                "type": "equals",
                "parameter": [
                    {"type": "template", "key": "arg0", "value": "{{_event}}"},
                    {"type": "template", "key": "arg1", "value": "JoinChat"}
                ]
            }]
        }, headers=h)
        join_chat_id = _trigger_ok(join_chat, "JoinChat")

        async def ct(body):
            r = await http.post(f"{wb}/tags", json=body, headers=h)
            if r.status_code not in (200, 201):
                logger.warning(f"tag '{body.get('name')}' retornou {r.status_code}: {r.text[:120]}")

        # Tags — Meta
        if pixel_id:
            pv_html = (
                "<script>\n"
                "!function(f,b,e,v,n,t,s){if(f.fbq)return;n=f.fbq=function(){n.callMethod?"
                "n.callMethod.apply(n,arguments):n.queue.push(arguments)};if(!f._fbq)f._fbq=n;"
                "n.push=n;n.loaded=!0;n.version='2.0';n.queue=[];t=b.createElement(e);t.async=!0;"
                "t.src=v;s=b.getElementsByTagName(e)[0];s.parentNode.insertBefore(t,s)}"
                f"(window,document,'script','https://connect.facebook.net/en_US/fbevents.js');\n"
                f"fbq('init','{pixel_id}');\nfbq('track','PageView');\n</script>"
            )
            await ct({"name": "Meta Pixel - PageView", "type": "html",
                      "parameter": [{"type": "template", "key": "html", "value": pv_html},
                                    {"type": "boolean", "key": "supportDocumentWrite", "value": "false"}],
                      "firingTriggerId": [str(pv_id)]})

            capi_pv_html = (
                "<script>\n(function(){\n"
                "var p={event_name:'PageView',event_id:'{{Event ID}}',source_url:window.location.href,"
                "user_agent:navigator.userAgent,fbc:'{{Cookie - _fbc}}',fbp:'{{Cookie - _fbp}}'};\n"
                "fetch('{{Trivo CAPI - URL}}/evento/{{Trivo CAPI - Client ID}}',"
                "{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p),keepalive:true})"
                ".catch(function(){});\n})();\n</script>"
            )
            await ct({"name": "Meta CAPI - PageView", "type": "html",
                      "parameter": [{"type": "template", "key": "html", "value": capi_pv_html},
                                    {"type": "boolean", "key": "supportDocumentWrite", "value": "false"}],
                      "firingTriggerId": [str(pv_id)]})

            lead_px_html = (
                "<script>\n"
                "if(typeof fbq!=='undefined'){fbq('track','Contact',{},{eventID:'{{Event ID}}'});}\n"
                "</script>"
            )
            await ct({"name": "Meta Pixel - Entrar em contato (Botão WhatsApp)", "type": "html",
                      "parameter": [{"type": "template", "key": "html", "value": lead_px_html},
                                    {"type": "boolean", "key": "supportDocumentWrite", "value": "false"}],
                      "firingTriggerId": [str(join_chat_id)]})

            lead_capi_html = (
                "<script>\n(function(){\n"
                "var p={event_name:'Contact',event_id:'{{Event ID}}',source_url:window.location.href,"
                "user_agent:navigator.userAgent,fbc:'{{Cookie - _fbc}}',fbp:'{{Cookie - _fbp}}'};\n"
                "fetch('{{Trivo CAPI - URL}}/evento/{{Trivo CAPI - Client ID}}',"
                "{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p),keepalive:true})"
                ".catch(function(){});\n})();\n</script>"
            )
            await ct({"name": "Meta CAPI - Entrar em contato (Botão WhatsApp)", "type": "html",
                      "parameter": [{"type": "template", "key": "html", "value": lead_capi_html},
                                    {"type": "boolean", "key": "supportDocumentWrite", "value": "false"}],
                      "firingTriggerId": [str(join_chat_id)]})

        # Tags — Google
        if google_ads_tag:
            await ct({"name": "Google Tag", "type": "googtag",
                      "parameter": [{"type": "template", "key": "tagId", "value": "{{Google Ads - Tag ID}}"}],
                      "firingTriggerId": [str(pv_id)]})
            await ct({"name": "Vinculador de Conversões", "type": "gclidw",
                      "parameter": [{"type": "boolean", "key": "enableCrossDomainLinking", "value": "false"},
                                    {"type": "boolean", "key": "enableUrlPassthrough", "value": "false"}],
                      "firingTriggerId": [str(pv_id)]})
            await ct({"name": "Google Ads - Conversão Botão WhatsApp", "type": "awct",
                      "parameter": [{"type": "template", "key": "conversionId", "value": "{{Google Ads - Tag ID}}"},
                                    {"type": "template", "key": "conversionLabel", "value": "{{Google Ads - Label Botão}}"}],
                      "firingTriggerId": [str(join_chat_id)],
                      "tagFiringOption": "ONCE_PER_EVENT"})

        # Tags — GA4
        if measurement_id:
            await ct({"name": "GA4 - PageView", "type": "gaawc",
                      "parameter": [{"type": "template", "key": "measurementId", "value": "{{GA4 - Measurement ID}}"},
                                    {"type": "boolean", "key": "sendPageView", "value": "true"}],
                      "firingTriggerId": [str(pv_id)]})
            await ct({"name": "GA4 - Entrar em contato (Botão WhatsApp)", "type": "gaawc",
                      "parameter": [{"type": "template", "key": "measurementId", "value": "{{GA4 - Measurement ID}}"},
                                    {"type": "boolean", "key": "sendPageView", "value": "false"},
                                    {"type": "template", "key": "eventName", "value": "contact"}],
                      "firingTriggerId": [str(join_chat_id)]})

    logger.info(f"[onboarding] entities criadas no workspace {ws_id}")
    return ws_id


async def _gtm_ensure_joinchat(token: str, public_id: str, account_id: str) -> dict:
    """
    Dado um GTM public_id (ex: GTM-5HRK22BF), cria o trigger JoinChat no Default Workspace
    se ainda não existir, e adiciona esse trigger às tags de WhatsApp/Lead/CAPI.
    Chamado automaticamente durante o onboarding quando gtm_id é informado.
    """
    base = f"https://tagmanager.googleapis.com/tagmanager/v2/accounts/{account_id}"
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.get(f"{base}/containers", headers=h)
        if r.status_code != 200:
            return {"ok": False, "motivo": f"Erro ao listar containers: {r.status_code}"}
        containers = r.json().get("container", [])
        container = next((c for c in containers if c.get("publicId") == public_id), None)
        if not container:
            return {"ok": False, "motivo": f"Container {public_id} não encontrado na conta {account_id}"}

        cid = container["containerId"]
        wb_base = f"{base}/containers/{cid}/workspaces"

        r = await http.get(wb_base, headers=h)
        workspaces = r.json().get("workspace", [])
        ws = next((w for w in workspaces if w.get("name") == "Default Workspace"),
                  workspaces[0] if workspaces else None)
        if not ws:
            return {"ok": False, "motivo": "Nenhum workspace encontrado no container"}

        ws_id = ws["workspaceId"]
        wb = f"{wb_base}/{ws_id}"

        # Verifica se JoinChat já existe
        r = await http.get(f"{wb}/triggers", headers=h)
        triggers = r.json().get("trigger", [])
        jc = next((t for t in triggers if
                   "JoinChat" in t.get("name", "") or
                   any(f.get("value") == "JoinChat" for f in t.get("customEventFilter", []))), None)

        if not jc:
            r = await http.post(f"{wb}/triggers", headers=h, json={
                "name": "Evento personalizado - JoinChat",
                "type": "customEvent",
                "customEventFilter": [{"type": "equals", "parameter": [
                    {"type": "template", "key": "arg0", "value": "{{_event}}"},
                    {"type": "template", "key": "arg1", "value": "JoinChat"}
                ]}]
            })
            if r.status_code not in (200, 201):
                return {"ok": False, "motivo": f"Erro ao criar trigger JoinChat: {r.text[:120]}"}
            jc = r.json()
            criado = True
        else:
            criado = False

        jc_id = str(jc["triggerId"])

        # Adiciona JoinChat às tags de WhatsApp/Lead/CAPI (que ainda não o têm)
        r = await http.get(f"{wb}/tags", headers=h)
        tags = r.json().get("tag", [])
        atualizadas = []
        for tag in tags:
            name = tag.get("name", "").lower()
            is_wa_tag = any(kw in name for kw in ["whatsapp", "lead", "capi", "contato"]) and "pageview" not in name
            if not is_wa_tag:
                continue
            firing = list(tag.get("firingTriggerId", []))
            if jc_id not in firing:
                firing.append(jc_id)
                tag["firingTriggerId"] = firing
                r2 = await http.put(f"{wb}/tags/{tag['tagId']}", headers=h, json=tag)
                if r2.status_code in (200, 201):
                    atualizadas.append(tag.get("name", tag["tagId"]))

    logger.info(f"[gtm_joinchat] {public_id} ws={ws_id} trigger_criado={criado} tags={atualizadas}")
    return {"ok": True, "container_id": cid, "workspace_id": ws_id,
            "joinchat_trigger_id": jc_id, "trigger_criado": criado, "tags_atualizadas": atualizadas}


async def _wp_install_gtm(wp_url: str, wp_user: str, wp_app_pass: str, gtm_id: str) -> dict:
    """
    Instala WPCode Lite no WordPress e injeta snippets GTM head+body via REST API.
    Autentica com Application Password (não a senha de login).
    """
    import base64

    base = wp_url.rstrip("/")
    if not base.startswith("http"):
        base = "https://" + base

    cred = base64.b64encode(f"{wp_user}:{wp_app_pass}".encode()).decode()
    h    = {"Authorization": f"Basic {cred}", "Content-Type": "application/json"}

    head_code = (
        "<!-- Google Tag Manager -->\n"
        "<script>(function(w,d,s,l,i){w[l]=w[l]||[];w[l].push({'gtm.start':\n"
        "new Date().getTime(),event:'gtm.js'});var f=d.getElementsByTagName(s)[0],\n"
        "j=d.createElement(s),dl=l!='dataLayer'?'&l='+l:'';j.async=true;j.src=\n"
        "'https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);\n"
        f"}})(window,document,'script','dataLayer','{gtm_id}');</script>\n"
        "<!-- End Google Tag Manager -->"
    )
    body_code = (
        "<!-- Google Tag Manager (noscript) -->\n"
        f'<noscript><iframe src="https://www.googletagmanager.com/ns.html?id={gtm_id}"\n'
        'height="0" width="0" style="display:none;visibility:hidden"></iframe></noscript>\n'
        "<!-- End Google Tag Manager (noscript) -->"
    )

    async with httpx.AsyncClient(timeout=30) as http:
        # 1. Verificar autenticação
        r = await http.get(f"{base}/wp-json/wp/v2/users/me", headers=h)
        if r.status_code == 401:
            return {"ok": False, "motivo": "Credenciais inválidas (usuário ou Application Password incorretos)"}
        if r.status_code != 200:
            return {"ok": False, "motivo": f"REST API inacessível ({r.status_code}) — verifique a URL do site"}

        # 2. Verificar/instalar WPCode Lite
        rp = await http.get(f"{base}/wp-json/wp/v2/plugins", headers=h)
        plugins = rp.json() if rp.status_code == 200 and isinstance(rp.json(), list) else []
        wpcode  = next((p for p in plugins if "insert-headers-and-footers" in p.get("plugin", "")), None)

        if not wpcode:
            ri = await http.post(f"{base}/wp-json/wp/v2/plugins", headers=h,
                                 json={"slug": "insert-headers-and-footers", "status": "active"})
            if ri.status_code not in (200, 201):
                return {"ok": False, "motivo": f"Não foi possível instalar o plugin WPCode: {ri.text[:120]}"}
        elif wpcode.get("status") != "active":
            await http.put(f"{base}/wp-json/wp/v2/plugins/{wpcode['plugin']}",
                           headers=h, json={"status": "active"})

        # 3. Criar snippets via WPCode REST API (v2.x)
        # WPCode usa title/status:"publish" como qualquer CPT do WordPress
        rh = await http.post(f"{base}/wp-json/wpcode/v1/snippets", headers=h, json={
            "title": f"GTM Head ({gtm_id})", "code": head_code,
            "code_type": "html", "location": "site_wide_header", "status": "publish",
        })
        rb = await http.post(f"{base}/wp-json/wpcode/v1/snippets", headers=h, json={
            "title": f"GTM Body ({gtm_id})", "code": body_code,
            "code_type": "html", "location": "site_wide_footer", "status": "publish",
        })
        logger.info(f"[wp] WPCode head={rh.status_code} body={rb.status_code}")
        head_ok = rh.status_code in (200, 201)
        body_ok = rb.status_code in (200, 201)

        if head_ok and body_ok:
            return {"ok": True, "metodo": "wpcode",
                    "head_id": rh.json().get("id"), "body_id": rb.json().get("id")}

        # Fallback: opções clássicas do IHF (1.x) via settings API
        rs = await http.post(f"{base}/wp-json/wp/v2/settings", headers=h, json={
            "ihf_insert_header": head_code, "ihf_insert_footer": body_code,
        })
        if rs.status_code in (200, 201):
            return {"ok": True, "metodo": "ihf-classic"}

        return {
            "ok": False, "plugin_instalado": True,
            "motivo": (
                f"Plugin instalado mas configuração automática falhou "
                f"(head={rh.status_code} body={rb.status_code}). "
                f"Configure manualmente: WP Admin → WPCode → Header & Footer."
            ),
        }


async def _gtm_push_completo(
    token: str, public_id: str, account_id: str,
    ga4_id: str, pixel_id: str, google_ads_tag: str,
    google_ads_label: str, client_id: str,
) -> dict:
    """
    Busca o container por public_id, cria workspace com todas as tags/triggers
    e publica automaticamente. Retorna {ok, publicado, workspace_id, version_id}.
    """
    base = f"https://tagmanager.googleapis.com/tagmanager/v2/accounts/{account_id}"
    h    = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # 1. Localizar container
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.get(f"{base}/containers", headers=h)
        if r.status_code != 200:
            return {"ok": False, "motivo": f"Erro ao listar containers GTM: {r.status_code}"}
        container = next(
            (c for c in r.json().get("container", []) if c.get("publicId") == public_id),
            None,
        )
        if not container:
            return {"ok": False, "motivo": f"Container {public_id} não encontrado na conta GTM"}
        cid = container["containerId"]

    # 2. Criar workspace + todas as entidades
    ws_id = await _criar_gtm_entities(
        token, account_id, cid, client_id,
        pixel_id, google_ads_tag, google_ads_label, ga4_id,
    )

    # 3. Criar versão e publicar
    base_cid = f"{base}/containers/{cid}"
    async with httpx.AsyncClient(timeout=30) as http:
        rv = await http.post(
            f"{base_cid}/workspaces/{ws_id}:create_version",
            json={"name": "Trivo Setup Automático",
                  "notes": "Publicado automaticamente pelo Trivo CAPI"},
            headers=h,
        )
        if rv.status_code not in (200, 201):
            logger.warning(f"[gtm_push] create_version {rv.status_code}: {rv.text[:200]}")
            return {"ok": True, "publicado": False, "workspace_id": ws_id,
                    "motivo_publicacao": f"Workspace criado mas versão falhou ({rv.status_code})"}

        version_id = rv.json().get("containerVersion", {}).get("containerVersionId", "")
        if not version_id:
            return {"ok": True, "publicado": False, "workspace_id": ws_id,
                    "motivo_publicacao": "version_id não retornado pela API"}

        rp = await http.post(f"{base_cid}/versions/{version_id}:publish", headers=h)
        publicado = rp.status_code in (200, 201)
        logger.info(f"[gtm_push] {public_id} ws={ws_id} v={version_id} publicado={publicado}")
        return {
            "ok": True,
            "publicado": publicado,
            "workspace_id": ws_id,
            "version_id": version_id,
            "motivo_publicacao": "" if publicado else rp.text[:120],
        }


async def _atualizar_render_clients_json(novo_cliente: dict) -> dict:
    """
    Atualiza CLIENTS_JSON no Render via API, adicionando novo_cliente.
    O Render faz redeploy automático ao detectar mudança na env var.
    Requer RENDER_API_KEY e RENDER_SERVICE_ID configurados.
    """
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"status": "skip", "motivo": "RENDER_API_KEY ou RENDER_SERVICE_ID não configurados"}

    h = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json",
         "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=20) as http:
        # 1. Busca todas as env vars atuais
        r = await http.get(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars",
            headers=h,
        )
        if r.status_code != 200:
            return {"status": "erro", "detalhe": f"GET env-vars: {r.status_code}"}

        items = r.json()  # [{"cursor": "...", "envVar": {"key": "...", "value": "..."}}, ...]
        env_map = {i["envVar"]["key"]: i["envVar"]["value"] for i in items if "envVar" in i}

        # 2. Atualiza CLIENTS_JSON
        try:
            clients = json.loads(env_map.get("CLIENTS_JSON", "[]"))
        except Exception:
            clients = []
        # Ao editar cliente existente: mescla com dados anteriores para não
        # perder campos que não foram enviados (ex: token de senha não preenchido)
        existente = next((c for c in clients if c.get("id") == novo_cliente.get("id")), {})
        if existente:
            merged = {**existente, **{k: v for k, v in novo_cliente.items() if v}}
        else:
            merged = novo_cliente
        clients = [c for c in clients if c.get("id") != merged["id"]]
        clients.append(merged)
        clients_json_str = json.dumps(clients, ensure_ascii=False)
        env_map["CLIENTS_JSON"] = clients_json_str
        # Atualiza o processo atual imediatamente (sem esperar redeploy do Render)
        os.environ["CLIENTS_JSON"] = clients_json_str

        # 3. Envia de volta
        payload = [{"key": k, "value": v} for k, v in env_map.items()]
        r2 = await http.put(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars",
            headers=h,
            json=payload,
        )
        if r2.status_code not in (200, 201):
            return {"status": "erro", "detalhe": f"PUT env-vars: {r2.status_code} {r2.text[:120]}"}

    logger.info(f"[onboarding] Render CLIENTS_JSON atualizado — {len(clients)} clientes")
    return {"status": "ok", "clientes_total": len(clients)}


@app.post("/onboarding")
async def onboarding(request: Request):
    """
    Registra um cliente: salva no CLIENTS_JSON e retorna os próximos passos.

    Payload:
      nome, url
      gtm_id?       — Container ID existente (ex: GTM-XXXXXXX)
      ga4_id?       — Measurement ID existente (ex: G-XXXXXXXXX)
      pixel_id?     — Meta Pixel ID
      meta_token?   — Meta CAPI Access Token
      google_ads_tag? — AW-XXXXXXXXXX
    """
    if ONBOARDING_KEY:
        if request.headers.get("X-API-Key", "") != ONBOARDING_KEY:
            raise HTTPException(status_code=401, detail="API key inválida")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON inválido")

    nome = body.get("nome", "").strip()
    url  = body.get("url",  "").strip()
    if not nome or not url:
        raise HTTPException(status_code=400, detail="nome e url são obrigatórios")

    gtm_id           = body.get("gtm_id", "").strip()
    ga4_id           = body.get("ga4_id", "").strip()
    pixel_id         = body.get("pixel_id", "").strip()
    meta_token       = body.get("meta_token", "").strip()
    google_ads_tag   = body.get("google_ads_tag", "").strip()
    google_ads_label = body.get("google_ads_label", "").strip()
    time_value       = body.get("time", "").strip()
    wp_user          = body.get("wp_user", "").strip()
    wp_app_password  = body.get("wp_app_password", "").strip()
    client_id        = _slug(nome)

    logger.info(f"[onboarding] registrando '{nome}' ({client_id})")

    entry: dict = {"id": client_id, "nome": nome, "url": url}
    if gtm_id:
        entry["gtm_id"] = gtm_id
    if ga4_id:
        entry["ga4_id"] = ga4_id
    if pixel_id:
        entry["pixel_id"] = pixel_id
    if meta_token:
        entry["meta_token"] = meta_token
    if google_ads_tag:
        entry["google_ads_id"]  = google_ads_tag.replace("AW-", "")
        entry["google_ads_tag"] = google_ads_tag
        if google_ads_label:
            entry["google_ads_label"] = google_ads_label
    if time_value in ("camisa10", "faixa-preta"):
        entry["time"] = time_value

    render_result = await _atualizar_render_clients_json(entry)
    render_ok = render_result["status"] == "ok"
    logger.info(f"[onboarding] Render: {render_result}")

    # Cria GA4 automaticamente se não foi informado um Measurement ID
    ga4_criado = False
    ga4_setup = {}
    if not ga4_id and (pixel_id or google_ads_tag or True):  # cria GA4 sempre que possível
        try:
            token_ga4 = await _gtm_access_token()
            ga4_result = await _criar_ga4(token_ga4, nome, url, GA4_ACCOUNT_ID)
            ga4_id = ga4_result["measurement_id"]
            ga4_criado = True
            ga4_setup = ga4_result
            entry["ga4_id"] = ga4_id
            entry["ga4_property_id"] = ga4_result["property_id"]
            logger.info(f"[onboarding] GA4 criado: property={ga4_result['property_id']} measurement={ga4_id}")
        except Exception as e:
            logger.warning(f"[onboarding] GA4 criação falhou: {e}")

    # Cria container GTM automaticamente se não foi informado um ID existente
    gtm_criado = False
    gtm_setup = {}
    if ga4_id or pixel_id or google_ads_tag:  # só faz sentido com pelo menos 1 rastreamento
        try:
            token = await _gtm_access_token()
            if not gtm_id:
                container = await _criar_gtm_container(token, nome, url, GTM_ACCOUNT_ID)
                gtm_id = container["public_id"]
                gtm_criado = True
                entry["gtm_id"] = gtm_id
                logger.info(f"[onboarding] Container GTM criado: {gtm_id}")
            gtm_setup = await _gtm_push_completo(
                token, gtm_id, GTM_ACCOUNT_ID,
                ga4_id, pixel_id, google_ads_tag, google_ads_label, client_id,
            )
            logger.info(f"[onboarding] GTM push: {gtm_setup}")
        except Exception as e:
            gtm_setup = {"ok": False, "motivo": str(e)[:120]}
            logger.warning(f"[onboarding] GTM push falhou: {e}")

    # Atualiza Render com os IDs finais (GA4 e GTM podem ter sido criados agora)
    if ga4_criado or gtm_criado:
        await _atualizar_render_clients_json(entry)

    # Instala GTM no WordPress automaticamente
    wp_setup = {}
    if gtm_id and wp_user and wp_app_password:
        try:
            wp_setup = await _wp_install_gtm(url, wp_user, wp_app_password, gtm_id)
            logger.info(f"[onboarding] WP install: {wp_setup}")
        except Exception as e:
            wp_setup = {"ok": False, "motivo": str(e)[:120]}
            logger.warning(f"[onboarding] WP install falhou: {e}")

    erros = [] if render_ok else [render_result.get("detalhe", "Erro Render")]
    if gtm_id and not gtm_setup.get("ok"):
        erros.append(f"GTM push: {gtm_setup.get('motivo', 'erro desconhecido')}")
    if wp_user and not wp_setup.get("ok"):
        erros.append(f"WP install: {wp_setup.get('motivo', 'erro desconhecido')}")

    return {
        "success": True,
        "client_id": client_id,
        "gtm": {
            "public_id": gtm_id,
            "criado": gtm_criado,
            "publicado": gtm_setup.get("publicado", False),
            "workspace_id": gtm_setup.get("workspace_id", ""),
            "version_id": gtm_setup.get("version_id", ""),
            "motivo": gtm_setup.get("motivo") or gtm_setup.get("motivo_publicacao", ""),
        } if gtm_id else {},
        "ga4": {
            "measurement_id": ga4_id,
            "property_id": ga4_setup.get("property_id", entry.get("ga4_property_id", "")),
            "criado": ga4_criado,
        } if ga4_id else {},
        "wp": {
            "instalado": wp_setup.get("ok", False),
            "metodo": wp_setup.get("metodo", ""),
            "motivo": wp_setup.get("motivo", ""),
            "plugin_instalado": wp_setup.get("plugin_instalado", False),
        } if (wp_user and wp_app_password) else {},
        "clients_json_entry": entry,
        "render_atualizado": render_ok,
        "erros": erros,
    }


# ─────────────────────────────────────────────
# Rota principal: recebe evento do GTM
# ─────────────────────────────────────────────

@app.post("/evento/{client_id}")
async def receber_evento(client_id: str, request: Request):
    """
    Recebe um evento disparado pelo GTM.
    Encaminha para Meta CAPI e/ou Google Ads conforme configuração do cliente.

    Payload esperado (JSON):
    {
        "event_name": "Lead",           // PageView, Lead, Purchase, etc.
        "event_id":   "uid-unico-123",  // deduplicação com o Pixel (Meta)
        "gclid":      "...",            // cookie _gcl_aw (Google Ads)
        "email":      "...",            // opcional — Advanced Matching / Enhanced Conv.
        "phone":      "11999998888",    // opcional
        "value":      0,                // opcional, para Purchase
        "currency":   "BRL",
        "source_url": "https://...",
        "ip":         "1.2.3.4",
        "user_agent": "Mozilla/...",
        "fbc":        "_fbc_...",       // cookie Meta
        "fbp":        "_fbp_..."        // cookie Meta
    }
    """
    clients = load_clients()

    if client_id not in clients:
        raise HTTPException(status_code=404, detail=f"Cliente '{client_id}' não encontrado")

    client = clients[client_id]

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON inválido")

    event_name = body.get("event_name", "Lead")
    event_id = body.get("event_id", str(time.time()))
    resultado = {"client": client_id, "event": event_name}

    # ── Meta CAPI ─────────────────────────────
    pixel_id = client.get("pixel_id")
    meta_token = client.get("meta_token")

    if pixel_id and meta_token:
        source_url = body.get("source_url", "")
        ip = (body.get("ip", "")
              or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (request.client.host if request.client else ""))
        user_agent = body.get("user_agent", "") or request.headers.get("user-agent", "")
        fbc = body.get("fbc", "")
        fbp = body.get("fbp", "")
        email = body.get("email", "")
        phone = body.get("phone", "")
        value = body.get("value", 0)
        currency = body.get("currency", "BRL")

        user_data = {}
        if email:
            user_data["em"] = [hash_value(email)]
        if phone:
            user_data["ph"] = [hash_value(normalize_phone(phone))]
        if ip:
            user_data["client_ip_address"] = ip
        if user_agent:
            user_data["client_user_agent"] = user_agent
        if fbc:
            user_data["fbc"] = fbc
        if fbp:
            user_data["fbp"] = fbp

        evento = {
            "event_name": event_name,
            "event_time": int(time.time()),
            "event_id": event_id,
            "event_source_url": source_url,
            "action_source": "website",
            "user_data": user_data,
        }
        if event_name == "Purchase" and value:
            evento["custom_data"] = {"value": value, "currency": currency}

        meta_payload = {"data": [evento]}
        test_code = client.get("test_code", "")
        if test_code:
            meta_payload["test_event_code"] = test_code

        meta_url = f"https://graph.facebook.com/v20.0/{pixel_id}/events?access_token={meta_token}"

        async with httpx.AsyncClient(timeout=10) as http:
            meta_resp = await http.post(meta_url, json=meta_payload)

        if meta_resp.status_code == 200:
            logger.info(f"[{client_id}] META CAPI OK — {event_name}")
            resultado["meta"] = "ok"
        else:
            logger.error(f"[{client_id}] META CAPI ERRO — {meta_resp.status_code}: {meta_resp.text[:200]}")
            resultado["meta"] = f"erro {meta_resp.status_code}"
    else:
        resultado["meta"] = "skip"

    # ── Google Ads ────────────────────────────
    # Só sobe conversão para eventos que representam ação (não PageView)
    if event_name != "PageView" and client.get("google_ads_id") and client.get("google_conv_id"):
        gads_result = await enviar_google_ads(client, body)
        if gads_result["status"] == "ok":
            logger.info(f"[{client_id}] GOOGLE ADS OK — {event_name}")
        elif gads_result["status"] == "erro":
            logger.error(f"[{client_id}] GOOGLE ADS ERRO — {gads_result.get('detalhe','')}")
        resultado["google_ads"] = gads_result["status"]
    else:
        resultado["google_ads"] = "skip"

    return resultado


# ─────────────────────────────────────────────
# Autenticação multi-usuário do painel
# ─────────────────────────────────────────────

import hashlib as _hashlib


_users_cache: list | None = None

def _load_users() -> list:
    global _users_cache
    if _users_cache is None:
        raw = os.environ.get("ONBOARDING_USERS", "[]")
        try:
            _users_cache = json.loads(raw)
        except Exception:
            _users_cache = []
    return _users_cache


def _hash_pass(password: str) -> str:
    return _hashlib.sha256(password.encode()).hexdigest()


def _make_token(username: str) -> str:
    secret = INVITE_CODE or RENDER_API_KEY or "trivo-secret"
    return _hashlib.sha256(f"trivo:{username}:{secret}".encode()).hexdigest()


async def _atualizar_render_users(novo_usuario: dict) -> dict:
    global _users_cache
    # Atualiza o cache em memória imediatamente (login funciona sem aguardar redeploy)
    current = list(_load_users())
    current = [u for u in current if u.get("username") != novo_usuario.get("username")]
    current.append(novo_usuario)
    _users_cache = current

    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"status": "skip", "motivo": "RENDER_API_KEY ou RENDER_SERVICE_ID não configurados"}
    h = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.get(f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars", headers=h)
        if r.status_code != 200:
            return {"status": "ok_local", "detalhe": f"Cache atualizado; GET Render: {r.status_code}"}
        items = r.json()
        env_map = {i["envVar"]["key"]: i["envVar"]["value"] for i in items if "envVar" in i}
        env_map["ONBOARDING_USERS"] = json.dumps(current, ensure_ascii=False)
        payload = [{"key": k, "value": v} for k, v in env_map.items()]
        r2 = await http.put(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars",
            headers=h,
            json=payload,
        )
        if r2.status_code not in (200, 201):
            return {"status": "ok_local", "detalhe": f"Cache atualizado; PUT Render: {r2.status_code}"}
    return {"status": "ok", "usuarios_total": len(current)}


@app.post("/register")
async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload inválido")

    username  = body.get("username", "").strip().lower()
    password  = body.get("password", "").strip()
    invite    = body.get("invite_code", "").strip()
    time_user = body.get("time", "").strip()

    if not username or not password:
        raise HTTPException(status_code=400, detail="Usuário e senha são obrigatórios")
    if not INVITE_CODE:
        raise HTTPException(status_code=503, detail="Cadastro desabilitado: INVITE_CODE não configurado")
    if invite != INVITE_CODE:
        raise HTTPException(status_code=403, detail="Código de convite inválido")
    if time_user not in ("camisa10", "faixa-preta"):
        raise HTTPException(status_code=400, detail="Escolha um time: camisa10 ou faixa-preta")

    users = _load_users()
    if any(u.get("username") == username for u in users):
        raise HTTPException(status_code=409, detail="Usuário já existe")

    novo = {"username": username, "password_hash": _hash_pass(password), "time": time_user}
    result = await _atualizar_render_users(novo)
    if result.get("status") == "erro":
        raise HTTPException(status_code=500, detail=result.get("detalhe", "Erro ao salvar"))

    return {"ok": True, "username": username}


@app.post("/login")
async def login(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload inválido")

    username = body.get("username", "").strip().lower()
    password = body.get("password", "").strip()

    # Tenta multi-usuário primeiro
    users = _load_users()
    if users:
        match = next((u for u in users if u.get("username") == username), None)
        if not match or match.get("password_hash") != _hash_pass(password):
            raise HTTPException(status_code=401, detail="Usuário ou senha incorretos")
        return {"token": _make_token(username), "username": username, "time": match.get("time", ""), "is_admin": match.get("admin", False)}

    # Fallback: variáveis legadas ONBOARDING_USER / ONBOARDING_PASS
    if not ONBOARDING_USER or not ONBOARDING_PASS:
        raise HTTPException(status_code=503, detail="Autenticação não configurada no servidor")
    if username != ONBOARDING_USER or password != ONBOARDING_PASS:
        raise HTTPException(status_code=401, detail="Usuário ou senha incorretos")
    return {"token": _make_token(ONBOARDING_USER), "username": ONBOARDING_USER}


@app.get("/auth/verify")
async def auth_verify(request: Request):
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()

    # Verifica contra todos os usuários registrados
    users = _load_users()
    if users:
        for u in users:
            if _make_token(u["username"]) == token:
                return {"valid": True, "username": u["username"], "time": u.get("time", ""), "is_admin": u.get("admin", False)}
        # Fallback legado dentro do mesmo bloco de users
        raise HTTPException(status_code=401, detail="Token inválido")

    # Fallback legado
    if not ONBOARDING_USER or not ONBOARDING_PASS:
        raise HTTPException(status_code=503, detail="Autenticação não configurada")
    if _make_token(ONBOARDING_USER) == token:
        return {"valid": True, "username": ONBOARDING_USER}
    raise HTTPException(status_code=401, detail="Token inválido")


# ─────────────────────────────────────────────
# Health check e diagnóstico
# ─────────────────────────────────────────────

@app.api_route("/", methods=["GET", "HEAD"])
def root():
    return {"status": "online", "servico": "Trivo CAPI", "versao": "2.0.0"}


@app.get("/painel")
def painel():
    return FileResponse("static/painel.html", media_type="text/html")


def _user_from_token(token: str) -> dict:
    """Retorna o dict do usuário autenticado, ou {} se não encontrado."""
    users = _load_users()
    for u in users:
        if _make_token(u["username"]) == token:
            return u
    return {}

def _user_time_from_token(token: str) -> str:
    return _user_from_token(token).get("time", "")

def _is_admin_token(token: str) -> bool:
    return bool(_user_from_token(token).get("admin", False))


@app.post("/admin/promote")
async def admin_promote(request: Request):
    """
    Promove um usuário a admin. Requer X-API-Key com o ONBOARDING_KEY.
    Body JSON: {"username": "fulano"}
    """
    key = ONBOARDING_KEY or INVITE_CODE
    if not key:
        raise HTTPException(status_code=503, detail="Chave de admin não configurada")
    if request.headers.get("X-API-Key", "") != key:
        raise HTTPException(status_code=401, detail="API key inválida")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON inválido")
    username = body.get("username", "").strip().lower()
    if not username:
        raise HTTPException(status_code=400, detail="username é obrigatório")
    users = _load_users()
    user = next((u for u in users if u.get("username") == username), None)
    if not user:
        raise HTTPException(status_code=404, detail=f"Usuário '{username}' não encontrado")
    user["admin"] = True
    result = await _atualizar_render_users(user)
    logger.info(f"[admin] '{username}' promovido a admin — Render: {result}")
    return {"ok": True, "username": username, "admin": True}


@app.get("/clientes")
async def listar_clientes(request: Request):
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()
    users = _load_users()
    valid = any(_make_token(u["username"]) == token for u in users) if users else (
        bool(ONBOARDING_USER) and _make_token(ONBOARDING_USER) == token
    )
    if not valid:
        raise HTTPException(status_code=401, detail="Token inválido")

    user_time = _user_time_from_token(token)
    is_admin = _is_admin_token(token)
    team_filter = request.query_params.get("team", "")  # admin pode filtrar por time
    clients = load_clients()

    def visivel(c: dict) -> bool:
        # Admin e legado vêem tudo (com filtro opcional por time)
        if is_admin or not user_time:
            return not team_filter or c.get("time", "") == team_filter
        client_time = c.get("time", "")
        # Sem time no container → visível para todos (ainda não atribuído)
        return not client_time or client_time == user_time

    clientes_visiveis = [(cid, c) for cid, c in clients.items() if visivel(c)]
    return {
        "total": len(clientes_visiveis),
        "clientes": [
            {
                "id": cid,
                "nome": c.get("nome", cid),
                "url": c.get("url", ""),
                "gtm_id": c.get("gtm_id", ""),
                "ga4_id": c.get("ga4_id", ""),
                "pixel_id": c.get("pixel_id", ""),
                "google_ads_id": c.get("google_ads_id", ""),
                "google_ads_tag": c.get("google_ads_tag", ""),
                "google_ads_label": c.get("google_ads_label", ""),
                "meta_token": c.get("meta_token", ""),
                "meta": bool(c.get("pixel_id") and c.get("meta_token")),
                "google_ads": bool(c.get("google_ads_id")),
                "time": c.get("time", ""),
            }
            for cid, c in clientes_visiveis
        ],
    }


@app.delete("/clientes/{client_id}")
async def excluir_cliente(client_id: str, request: Request):
    """Remove um container. Apenas admins."""
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()

    if not _is_admin_token(token):
        raise HTTPException(status_code=403, detail="Apenas administradores podem excluir containers")

    clients = load_clients()
    if client_id not in clients:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")

    nova_lista = [c for cid, c in clients.items() if cid != client_id]
    clients_json_str = json.dumps(nova_lista, ensure_ascii=False)
    os.environ["CLIENTS_JSON"] = clients_json_str

    if RENDER_API_KEY and RENDER_SERVICE_ID:
        h = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json",
             "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.get(
                f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars", headers=h)
            if r.status_code == 200:
                items = r.json()
                env_map = {i["envVar"]["key"]: i["envVar"]["value"] for i in items if "envVar" in i}
                env_map["CLIENTS_JSON"] = clients_json_str
                payload = [{"key": k, "value": v} for k, v in env_map.items()]
                await http.put(
                    f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars",
                    headers=h, json=payload)

    logger.info(f"[excluir] '{client_id}' removido — {len(nova_lista)} containers restantes")
    return {"ok": True, "client_id": client_id}


@app.patch("/clientes/{client_id}/time")
async def definir_time_cliente(client_id: str, request: Request):
    """Define o time de um container. Admin pode alterar a qualquer momento; outros usuários só podem definir uma vez."""
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()
    users = _load_users()
    valid = any(_make_token(u["username"]) == token for u in users) if users else (
        bool(ONBOARDING_USER) and _make_token(ONBOARDING_USER) == token
    )
    if not valid:
        raise HTTPException(status_code=401, detail="Token inválido")

    is_admin = _is_admin_token(token)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload inválido")

    time_novo = body.get("time", "").strip()
    if time_novo not in ("camisa10", "faixa-preta"):
        raise HTTPException(status_code=400, detail="Time inválido: use camisa10 ou faixa-preta")

    clients = load_clients()
    if client_id not in clients:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")

    c = clients[client_id]
    if c.get("time") and not is_admin:
        raise HTTPException(status_code=409, detail=f"Time já definido como '{c['time']}' — não pode ser alterado")

    result = await _atualizar_render_clients_json({**c, "time": time_novo})
    if result.get("status") == "erro":
        raise HTTPException(status_code=500, detail=result.get("detalhe", "Erro ao salvar"))

    return {"ok": True, "client_id": client_id, "time": time_novo}


@app.patch("/clientes/{client_id}/wp-instalado")
async def marcar_wp_instalado(client_id: str, request: Request):
    """Marca WordPress como instalado manualmente."""
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()
    users = _load_users()
    valid = any(_make_token(u["username"]) == token for u in users) if users else (
        bool(ONBOARDING_USER) and _make_token(ONBOARDING_USER) == token
    )
    if not valid:
        raise HTTPException(status_code=401, detail="Token inválido")

    clients = load_clients()
    if client_id not in clients:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")

    c = clients[client_id]
    c["wp"] = {**c.get("wp", {}), "instalado": True, "metodo": "manual"}
    result = await _atualizar_render_clients_json(c)
    if result.get("status") == "erro":
        raise HTTPException(status_code=500, detail=result.get("detalhe", "Erro ao salvar"))

    return {"ok": True, "client_id": client_id}


@app.get("/saude/{client_id}")
async def saude_cliente(client_id: str):
    """Verificação ao vivo: valida token Meta via Graph API e detecta GTM no site."""
    clients = load_clients()
    if client_id not in clients:
        return {"status": "nao_encontrado", "client_id": client_id}
    c = clients[client_id]
    resultado: dict = {}

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as http:
        # ── Meta CAPI: valida token contra a Graph API ──────────────────────
        pixel_id = c.get("pixel_id", "")
        meta_token = c.get("meta_token", "")
        if pixel_id and meta_token:
            try:
                r = await http.get(
                    f"https://graph.facebook.com/v20.0/{pixel_id}",
                    params={"fields": "name", "access_token": meta_token},
                )
                if r.status_code == 200:
                    nome_pixel = r.json().get("name", pixel_id)
                    resultado["meta"] = {"ok": True, "msg": f"Token válido — Pixel: {nome_pixel}"}
                else:
                    err = r.json().get("error", {})
                    code = err.get("code")
                    if code == 100:
                        # Erro 100 = sem permissão de LEITURA de metadados do pixel,
                        # mas o token é válido para enviar eventos CAPI (comportamento normal
                        # de tokens gerados pelo Gerenciador de Eventos)
                        resultado["meta"] = {"ok": True, "msg": "Token CAPI ativo ✓"}
                    else:
                        resultado["meta"] = {
                            "ok": False,
                            "msg": err.get("message", "Token inválido"),
                            "code": code,
                        }
            except Exception as e:
                resultado["meta"] = {"ok": False, "msg": f"Erro na verificação: {str(e)[:120]}"}
        elif pixel_id:
            resultado["meta"] = {"ok": False, "msg": "Pixel configurado mas token de acesso ausente"}
        else:
            resultado["meta"] = {"ok": None, "msg": "Meta não configurado"}

        # ── GTM: verifica se o script está instalado no site do cliente ──────
        gtm_id = c.get("gtm_id", "")
        site_url = c.get("url", "")
        resultado["url_verificada"] = site_url  # debug: URL que o servidor está acessando
        if gtm_id and site_url:
            try:
                r = await http.get(
                    site_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Accept-Encoding": "gzip, deflate",  # evita brotli (httpx precisa de lib extra pra brotli)
                    },
                )
                html = r.text
                # Detecta plugins de performance que removem scripts do HTML inicial
                lazy_plugins = [
                    "RocketLazyLoad",         # WP Rocket
                    "data-rocketlazyloadsrc", # WP Rocket (src renomeado)
                    'type="litespeed/javascript"',  # LiteSpeed Cache
                    "data-optimized-by-wpo",  # WP Optimize
                    "data-cfasync",           # Cloudflare Rocket Loader
                ]
                usa_lazy = any(p in html for p in lazy_plugins)

                if r.status_code >= 500:
                    resultado["gtm_site"] = {
                        "ok": None,
                        "msg": f"Site retornou erro {r.status_code} — não foi possível verificar instalação do GTM",
                    }
                elif gtm_id in html or "googletagmanager" in html:
                    resultado["gtm_site"] = {"ok": True, "msg": "GTM detectado no HTML do site"}
                elif usa_lazy:
                    resultado["gtm_site"] = {
                        "ok": None,
                        "msg": f"Não verificável: site usa plugin de performance (WP Rocket / LiteSpeed) que carrega scripts via JS. Confirme pelo GTM Tag Assistant no Chrome.",
                    }
                else:
                    resultado["gtm_site"] = {
                        "ok": False,
                        "msg": f"{gtm_id} não encontrado no HTML (url: {site_url})",
                    }
            except Exception as e:
                resultado["gtm_site"] = {
                    "ok": None,
                    "msg": f"Não foi possível acessar o site ({site_url}): {str(e)[:80]}",
                }
        elif gtm_id:
            resultado["gtm_site"] = {"ok": None, "msg": "URL do site não informada — instale o snippet manualmente"}
        else:
            resultado["gtm_site"] = {"ok": None, "msg": "GTM não configurado"}

        # ── Google Ads: verificação de formato (sem OAuth por cliente) ───────
        ads_id = c.get("google_ads_id", "")
        ads_label = c.get("google_ads_label", "")
        if ads_id:
            resultado["google_ads"] = {
                "ok": True,
                "msg": f"Tag AW-{ads_id}" + (f" / label {ads_label}" if ads_label else " — rótulo de conversão não informado"),
            }
        else:
            resultado["google_ads"] = {"ok": None, "msg": "Google Ads não configurado (opcional)"}

    return {"status": "ok", "client_id": client_id, "checks": resultado}


@app.get("/verificar/{client_id}")
def verificar_cliente(client_id: str):
    clients = load_clients()
    if client_id not in clients:
        return {"status": "nao_encontrado", "client_id": client_id}
    c = clients[client_id]
    tem_meta = bool(c.get("pixel_id") and c.get("meta_token"))
    tem_google = bool(c.get("google_ads_id"))
    tem_google_upload = bool(c.get("google_ads_id") and c.get("google_conv_id"))
    return {
        "status": "ok",
        "client_id": client_id,
        "providers": {
            "meta_capi": tem_meta,
            "google_ads_gtm": tem_google,
            "google_ads_server": tem_google_upload,
        },
        "pixel_id": c.get("pixel_id", ""),
        "google_ads_id": c.get("google_ads_id", ""),
    }


# ─────────────────────────────────────────────
# CAMADA CRM — desativada por padrão
# Descomentar quando o cliente tiver Kommo ou Bolten
# ─────────────────────────────────────────────

# @app.post("/webhook/{client_id}/kommo")
# async def webhook_kommo(client_id: str, request: Request, status: str = "novo"):
#     """
#     Recebe webhook do Kommo quando lead muda de etapa.
#     Busca telefone na API do Kommo e envia para Meta CAPI + Google Ads.
#
#     Variáveis necessárias no cliente:
#       kommo_token, kommo_subdominio
#     Mapeamento: status=novo → Lead, status=fechado → Purchase
#     """
#     # Ativar: ver ponte-marmoraria/main.py para implementação completa
#     pass


# @app.post("/webhook/{client_id}/bolten")
# async def webhook_bolten(client_id: str, request: Request, status: str = "novo"):
#     """
#     Recebe webhook do Bolten quando lead muda de etapa.
#     Bolten envia telefone diretamente no JSON — mais simples que Kommo.
#
#     Variáveis necessárias no cliente:
#       bolten_api_key
#     """
#     # Ativar: ver ponte-marmoraria/main.py para implementação completa
#     pass
