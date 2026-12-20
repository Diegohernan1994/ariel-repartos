import base64
import html
import smtplib
import ssl
from email.message import EmailMessage

from db import create_support_report, now_cordoba, update_support_report

DEFAULT_SUPPORT_EMAIL = "ctapls2021@gmail.com"
ALLOWED_IMAGE_MIMES = {
    "image/png": ("image", "png", ".png"),
    "image/jpeg": ("image", "jpeg", ".jpg"),
    "image/jpg": ("image", "jpeg", ".jpg"),
    "image/webp": ("image", "webp", ".webp"),
}
MAX_ATTACHMENTS = 4
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


def _decode_attachments(raw_attachments: list[dict] | None) -> list[dict]:
    decoded = []
    for idx, att in enumerate((raw_attachments or [])[:MAX_ATTACHMENTS]):
        if not isinstance(att, dict):
            continue
        b64 = str(att.get("data_base64") or "").strip()
        if not b64:
            continue
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        mime = str(att.get("mime") or "image/jpeg").lower().strip()
        maintype, subtype, ext = ALLOWED_IMAGE_MIMES.get(mime, ("image", "jpeg", ".jpg"))
        try:
            raw = base64.b64decode(b64)
        except Exception:
            continue
        if not raw or len(raw) > MAX_ATTACHMENT_BYTES:
            continue
        name = str(att.get("filename") or f"captura-{idx + 1}{ext}").strip()
        if not any(name.lower().endswith(e) for e in (".png", ".jpg", ".jpeg", ".webp")):
            name = f"{name}{ext}"
        decoded.append(
            {
                "filename": name,
                "maintype": maintype,
                "subtype": subtype,
                "bytes": raw,
            }
        )
    return decoded


def build_support_email(report: dict, attachments: list[dict], to_email: str, from_email: str) -> EmailMessage:
    category = report.get("category") or "Soporte"
    desc = (report.get("description") or "").strip()
    short_title = (desc[:60] + "...") if len(desc) > 60 else (desc or "Nuevo reporte")
    when_str = now_cordoba().strftime("%d/%m/%Y %H:%M hs (Córdoba)")

    msg = EmailMessage()
    msg["Subject"] = f"[Ariel Repartos · Soporte] {category}: {short_title}"
    msg["From"] = from_email
    msg["To"] = to_email

    plain = "\n".join(
        [
            f"Nuevo reporte de soporte desde Ariel Repartos (#{report.get('id', '-')})",
            f"Fecha: {when_str}",
            f"Tipo: {category}",
            f"Fecha activa en la app: {report.get('app_date') or '-'}",
            f"Dispositivo / Navegador: {report.get('device_info') or '-'}",
            "",
            "1) Qué pasó o qué se necesita:",
            desc or "(sin detalle)",
            "",
            "2) Dónde ocurre / Cómo debería funcionar:",
            (report.get("context_detail") or "").strip() or "(sin detalle adicional)",
            "",
            f"Capturas adjuntas: {len(attachments)}",
        ]
    )
    msg.set_content(plain)

    esc = html.escape
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; color:#1f2937; max-width:620px; line-height:1.5;">
      <div style="background:#0a265c; color:#ffffff; padding:16px 20px; border-radius:10px 10px 0 0;">
        <div style="font-size:12px; opacity:0.85;">Ariel Repartos · Reporte #{esc(str(report.get('id', '-')))}</div>
        <h2 style="margin:4px 0 0; font-size:18px;">{esc(category)}</h2>
      </div>
      <div style="border:1px solid #e5e7eb; border-top:none; padding:18px 20px; border-radius:0 0 10px 10px; background:#ffffff;">
        <p style="margin:0 0 12px; font-size:13px; color:#4b5563;">
          <strong>Fecha:</strong> {esc(when_str)}<br/>
          <strong>Fecha activa en la app:</strong> {esc(report.get('app_date') or '-')}<br/>
          <strong>Dispositivo:</strong> {esc(report.get('device_info') or '-')}
        </p>
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:12px 14px; margin-bottom:12px;">
          <div style="font-size:12px; font-weight:700; color:#0a265c; margin-bottom:4px;">Qué pasó o qué se necesita</div>
          <div style="white-space:pre-wrap; font-size:14px;">{esc(desc or '(sin detalle)')}</div>
        </div>
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:12px 14px; margin-bottom:12px;">
          <div style="font-size:12px; font-weight:700; color:#0a265c; margin-bottom:4px;">Dónde ocurre / Cómo debería funcionar</div>
          <div style="white-space:pre-wrap; font-size:14px;">{esc((report.get('context_detail') or '').strip() or '(sin detalle adicional)')}</div>
        </div>
        <p style="margin:0; font-size:13px; color:#374151;">
          <strong>Capturas adjuntas:</strong> {len(attachments)}
        </p>
      </div>
    </div>
    """
    msg.add_alternative(html_body, subtype="html")

    for att in attachments:
        msg.add_attachment(
            att["bytes"],
            maintype=att["maintype"],
            subtype=att["subtype"],
            filename=att["filename"],
        )
    return msg


def submit_support_report(payload: dict, settings: dict) -> dict:
    category = str(payload.get("category") or "Mejora / Soporte").strip()
    description = str(payload.get("description") or "").strip()
    context_detail = str(payload.get("context_detail") or "").strip()
    app_date = str(payload.get("app_date") or "").strip()
    device_info = str(payload.get("device_info") or "").strip()

    if not description:
        raise ValueError("Contame brevemente qué pasó o qué mejora necesitás antes de enviar.")

    attachments = _decode_attachments(payload.get("attachments"))
    to_email = (settings.get("support_email") or DEFAULT_SUPPORT_EMAIL).strip() or DEFAULT_SUPPORT_EMAIL

    saved = create_support_report(
        {
            "category": category,
            "description": description,
            "context_detail": context_detail,
            "app_date": app_date,
            "device_info": device_info,
            "attachments_count": len(attachments),
            "target_email": to_email,
        }
    )

    smtp_host = (settings.get("smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(settings.get("smtp_port") or 587)
    smtp_user = (settings.get("smtp_user") or "").strip()
    smtp_pass = (settings.get("smtp_pass") or "").strip()

    if not smtp_user or not smtp_pass:
        err_msg = "Falta configurar el correo SMTP (usuario y contraseña de aplicación) en Configuración."
        update_support_report(saved["id"], {"email_sent": 0, "email_error": err_msg})
        return {
            "ok": True,
            "report_id": saved["id"],
            "email_sent": False,
            "target_email": to_email,
            "attachments_count": len(attachments),
            "warning": err_msg,
        }

    msg = build_support_email(saved, attachments, to_email=to_email, from_email=smtp_user)

    try:
        if smtp_port == 465:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20, context=context) as server:
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        update_support_report(saved["id"], {"email_sent": 1, "email_error": ""})
        return {
            "ok": True,
            "report_id": saved["id"],
            "email_sent": True,
            "target_email": to_email,
            "attachments_count": len(attachments),
        }
    except Exception as exc:
        err_msg = f"No pude enviar el mail SMTP: {exc}"
        update_support_report(saved["id"], {"email_sent": 0, "email_error": err_msg})
        return {
            "ok": True,
            "report_id": saved["id"],
            "email_sent": False,
            "target_email": to_email,
            "attachments_count": len(attachments),
            "warning": err_msg,
        }
