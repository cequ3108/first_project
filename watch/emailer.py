"""Send the daily report through Gmail SMTP. Password comes from env only."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape

# Cursor/WARP intercepts these ranges; TCP connects but SMTP banner is empty.
_HIJACK_NETS = (ipaddress.ip_network("198.18.0.0/15"),)
_DOH_URLS = (
    "https://cloudflare-dns.com/dns-query?name={host}&type=A",
    "https://dns.google/resolve?name={host}&type=A",
)


def mail_config(default_to: str = "") -> dict[str, str]:
    to_addr = (os.environ.get("MAIL_TO") or os.environ.get("UANALYZE_EMAIL") or default_to).strip()
    from_addr = (os.environ.get("MAIL_FROM") or os.environ.get("UANALYZE_EMAIL") or to_addr).strip()
    password = (os.environ.get("GMAIL_APP_PASSWORD") or os.environ.get("SMTP_PASS") or "").replace(" ", "")
    return {
        "to": to_addr,
        "from": from_addr,
        "password": password,
        "host": os.environ.get("SMTP_HOST") or "smtp.gmail.com",
        "port": os.environ.get("SMTP_PORT") or "587",
    }


def markdown_to_html(markdown: str) -> str:
    lines = markdown.splitlines()
    parts = ['<div style="font-family:PingFang TC,Microsoft JhengHei,sans-serif;line-height:1.5;">']
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1]):
            table = [line]
            i += 1
            while i < len(lines) and lines[i].startswith("|"):
                table.append(lines[i])
                i += 1
            parts.append(_table_html(table))
            continue
        if line.startswith("# "):
            parts.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.startswith("## "):
            parts.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("### "):
            parts.append(f"<h3>{_inline(line[4:])}</h3>")
        elif line.startswith("- "):
            parts.append(f"<p>{_inline(line[2:])}</p>")
        elif line.strip() == "":
            parts.append("")
        else:
            parts.append(f"<p>{_inline(line)}</p>")
        i += 1
    parts.append("</div>")
    return "\n".join(parts)


def _inline(text: str) -> str:
    text = escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', text)
    return text


def _table_html(rows: list[str]) -> str:
    body = ['<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;">']
    for index, row in enumerate(rows):
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if index == 1 and all(re.fullmatch(r":?-{2,}:?", cell.replace(" ", "")) for cell in cells):
            continue
        tag = "th" if index == 0 else "td"
        body.append("<tr>" + "".join(f"<{tag}>{_inline(cell)}</{tag}>" for cell in cells) + "</tr>")
    body.append("</table>")
    return "\n".join(body)


def require_email_ready(default_to: str = "") -> dict[str, str]:
    """Fail early with a phone-setup hint when Cursor secrets are missing."""
    cfg = mail_config(default_to)
    if not cfg["to"]:
        raise RuntimeError(
            "沒有收件信箱。請在 Cursor Secrets 設 MAIL_TO，或在 watch/communities.json 填 mail_to。"
        )
    if not cfg["password"]:
        raise RuntimeError(
            "缺少 GMAIL_APP_PASSWORD。請用手機打開 "
            "https://cursor.com/dashboard/cloud-agents → Secrets，"
            "新增 GMAIL_APP_PASSWORD（Gmail 應用程式密碼）。不要把密碼寫進倉庫或 GitHub。"
        )
    return cfg


def ip_dns_hijacked(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _HIJACK_NETS)


def _unique_ips(candidates: list[str]) -> list[str]:
    seen: list[str] = []
    for ip in candidates:
        ip = (ip or "").strip()
        if ip and ip not in seen:
            seen.append(ip)
    return seen


def _doh_lookup(host: str) -> list[str]:
    found: list[str] = []
    for template in _DOH_URLS:
        try:
            request = urllib.request.Request(
                template.format(host=host),
                headers={"Accept": "application/dns-json"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
            for answer in payload.get("Answer") or []:
                if int(answer.get("type") or 0) == 1 and answer.get("data"):
                    ip = str(answer["data"]).strip()
                    if ip and not ip_dns_hijacked(ip):
                        found.append(ip)
            if found:
                return _unique_ips(found)
        except Exception:  # noqa: BLE001 — try the next resolver
            continue
    return _unique_ips(found)


def resolve_smtp_targets(host: str) -> list[str]:
    """Prefer real IPv4s. Skip WARP fake IPs that black-hole SMTP."""
    dns_ips: list[str] = []
    try:
        for item in socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM):
            dns_ips.append(item[4][0])
    except OSError:
        pass
    usable = [ip for ip in _unique_ips(dns_ips) if not ip_dns_hijacked(ip)]
    if usable:
        return usable
    doh_ips = _doh_lookup(host)
    if doh_ips:
        return doh_ips
    return _unique_ips(dns_ips) or [host]


def _connect_smtp(host: str, port: int, timeout: int = 30) -> smtplib.SMTP:
    errors: list[str] = []
    context = ssl.create_default_context()
    for target in resolve_smtp_targets(host):
        smtp: smtplib.SMTP | None = None
        try:
            smtp = smtplib.SMTP(timeout=timeout)
            smtp._host = host
            code, _msg = smtp.connect(target, port)
            if code >= 400:
                raise smtplib.SMTPConnectError(code, "connect refused")
            smtp.starttls(context=context)
            smtp.ehlo()
            return smtp
        except Exception as exc:  # noqa: BLE001 — try next IP / then SMTPS
            errors.append(f"{target}:{port} {type(exc).__name__}")
            if smtp is not None:
                try:
                    smtp.close()
                except Exception:  # noqa: BLE001
                    pass
    for target in resolve_smtp_targets(host):
        smtp = None
        try:
            smtp = smtplib.SMTP_SSL(timeout=timeout, context=context)
            smtp._host = host
            smtp.connect(target, 465)
            smtp.ehlo()
            return smtp
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target}:465 {type(exc).__name__}")
            if smtp is not None:
                try:
                    smtp.close()
                except Exception:  # noqa: BLE001
                    pass
    raise RuntimeError("SMTP 連不上 " + host + "：" + "; ".join(errors[:6]))


def send_report(subject: str, markdown: str, default_to: str = "") -> str:
    cfg = require_email_ready(default_to)

    html = markdown_to_html(markdown)
    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = cfg["from"]
    message["To"] = cfg["to"]
    message.attach(MIMEText(markdown, "plain", "utf-8"))
    message.attach(MIMEText(html, "html", "utf-8"))

    smtp = _connect_smtp(cfg["host"], int(cfg["port"]))
    try:
        smtp.login(cfg["from"], cfg["password"])
        smtp.sendmail(cfg["from"], [cfg["to"]], message.as_string())
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            smtp.close()
    return cfg["to"]
