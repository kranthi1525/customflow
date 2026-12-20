"""
CustomFlow Certificate Generator — Flask backend
Generates all PDFs in-memory. No output folder on the server.
Files are streamed directly to the browser as ZIP or individual downloads.
"""

import os, io, base64, zipfile, uuid, threading, json
import qrcode
from qrcode.image.pil import PilImage
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template
from flask_cors import CORS
from PIL import Image, ImageDraw, ImageFont
import pandas as pd
from reportlab.pdfgen import canvas as rl_canvas
from PyPDF2 import PdfReader, PdfWriter
import requests as http_requests

app = Flask(__name__)
CORS(app)

# Only temp dirs for uploads/fonts — NO output dir needed
UPLOAD_DIR = Path("uploads")
FONT_DIR   = Path("fonts")
PHOTO_DIR  = Path("photos")
for d in [UPLOAD_DIR, FONT_DIR, PHOTO_DIR]:
    d.mkdir(exist_ok=True)

# Session store — generated PDFs kept as bytes in memory
sessions = {}
generation_progress = {}


# ─────────────────────────────────────────────
#  Font & drawing helpers
# ─────────────────────────────────────────────

def get_font(font_b64, size):
    try:
        if font_b64:
            return ImageFont.truetype(io.BytesIO(base64.b64decode(font_b64)), size)
    except: pass
    try:
        return ImageFont.truetype("arial.ttf", size)
    except:
        return ImageFont.load_default()


def draw_centered(draw, text, pos, font, color):
    """Draw text centered at pos — word-by-word to bypass PIL space bug."""
    x_center, y_center = int(pos[0]), int(pos[1])
    words = text.split(' ')
    try:
        word_widths = [draw.textlength(w, font=font) for w in words]
        full_w  = draw.textlength(text, font=font)
        words_w = sum(word_widths)
        space_w = (full_w - words_w) / max(len(words) - 1, 1) if len(words) > 1 else 0
        total_w = words_w + space_w * (len(words) - 1)
        ascent, descent = font.getmetrics()
        total_h = ascent + descent
        x = x_center - total_w / 2
        y = y_center - total_h / 2
        for word, ww in zip(words, word_widths):
            draw.text((x, y), word, fill=color, font=font)
            x += ww + space_w
    except Exception:
        try:
            draw.text((x_center, y_center), text, fill=color, font=font, anchor="mm")
        except Exception:
            draw.text((x_center - len(text)*4, y_center - 8), text, fill=color, font=font)


def place_photo_on_cert(cert_img, photo_bytes, photo_cfg):
    """
    Composite a student photo onto the certificate image.

    photo_cfg keys:
      position  : [cx, cy]  — center point on certificate
      width     : int        — target width in original px
      height    : int        — target height in original px
      fit_mode  : "crop"     — crop to fill box (face-friendly, no distortion)
                  "stretch"  — stretch to exact box (may distort)
                  "fit"      — fit inside box, letterbox transparent area
                  "fill"     — alias for crop
      corner_radius: int     — round corners (0 = square)
    """
    try:
        photo = Image.open(io.BytesIO(photo_bytes)).convert("RGBA")
        cx, cy = int(photo_cfg["position"][0]), int(photo_cfg["position"][1])
        tw, th  = int(photo_cfg.get("width", 150)),  int(photo_cfg.get("height", 150))
        mode    = photo_cfg.get("fit_mode", "crop").lower()
        radius  = int(photo_cfg.get("corner_radius", 0))

        pw, ph  = photo.size

        if mode == "stretch":
            resized = photo.resize((tw, th), Image.Resampling.LANCZOS)

        elif mode in ("crop", "fill"):
            # Scale so smallest dimension fills the box, then center-crop
            scale  = max(tw / pw, th / ph)
            nw, nh = int(pw * scale), int(ph * scale)
            resized = photo.resize((nw, nh), Image.Resampling.LANCZOS)
            left   = (nw - tw) // 2
            top    = (nh - th) // 2
            resized = resized.crop((left, top, left + tw, top + th))

        else:  # "fit" — keep aspect ratio, pad transparent
            scale  = min(tw / pw, th / ph)
            nw, nh = int(pw * scale), int(ph * scale)
            small  = photo.resize((nw, nh), Image.Resampling.LANCZOS)
            resized = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            paste_x = (tw - nw) // 2
            paste_y = (th - nh) // 2
            resized.paste(small, (paste_x, paste_y))

        # Apply rounded corners mask
        if radius > 0:
            mask = Image.new("L", (tw, th), 0)
            from PIL import ImageDraw as _ID
            md = _ID.Draw(mask)
            md.rounded_rectangle((0, 0, tw, th), radius=radius, fill=255)
            resized.putalpha(mask)

        # Composite onto certificate
        base = cert_img.convert("RGBA")
        px   = cx - tw // 2
        py   = cy - th // 2
        base.paste(resized, (px, py), resized)
        return base.convert("RGB")

    except Exception as e:
        print(f"Photo placement error: {e}")
        return cert_img



def generate_qr_image(url, size_px, qr_color="#000000", bg_color="#FFFFFF",
                       error_correction="H", border=2):
    """
    Generate a QR code PIL image from a URL string.

    url             : the link to encode
    size_px         : final square size in pixels (e.g. 150)
    qr_color        : foreground color  (default black)
    bg_color        : background color  (default white, use "transparent" for RGBA)
    error_correction: L / M / Q / H  (H = most redundant, best for logos)
    border          : quiet zone in modules (default 2, standard is 4)
    """
    ec_map = {
        "L": qrcode.constants.ERROR_CORRECT_L,
        "M": qrcode.constants.ERROR_CORRECT_M,
        "Q": qrcode.constants.ERROR_CORRECT_Q,
        "H": qrcode.constants.ERROR_CORRECT_H,
    }
    ec = ec_map.get(str(error_correction).upper(), qrcode.constants.ERROR_CORRECT_H)

    transparent_bg = str(bg_color).lower() in ("transparent", "none", "")

    qr = qrcode.QRCode(
        version=None,                # auto-size
        error_correction=ec,
        box_size=10,
        border=border,
    )
    qr.add_data(url)
    qr.make(fit=True)

    if transparent_bg:
        img = qr.make_image(fill_color=qr_color, back_color=None,
                             image_factory=qrcode.image.pil.PilImage)
        img = img.convert("RGBA")
        # Make white pixels transparent
        data = img.getdata()
        new_data = []
        for px in data:
            if px[0] > 200 and px[1] > 200 and px[2] > 200:
                new_data.append((255, 255, 255, 0))
            else:
                r, g, b = int(qr_color[1:3],16), int(qr_color[3:5],16), int(qr_color[5:7],16)
                new_data.append((r, g, b, 255))
        img.putdata(new_data)
    else:
        img = qr.make_image(fill_color=qr_color, back_color=bg_color)
        img = img.convert("RGBA")

    # Resize to requested pixel size
    img = img.resize((size_px, size_px), Image.Resampling.LANCZOS)
    return img


def place_qr_on_cert(cert_img, url, qr_cfg):
    """
    Generate a QR code from url and composite it onto the certificate.

    qr_cfg keys:
      position      : [cx, cy]   — center point on certificate
      size          : int         — QR code square size in px (default 150)
      qr_color      : str         — foreground hex color (default #000000)
      bg_color      : str         — background hex / "transparent" (default #FFFFFF)
      error_correction: str       — L/M/Q/H (default H)
      border        : int         — quiet zone modules (default 2)
      label         : str         — optional text below QR (e.g. "SCAN TO VERIFY")
      label_font_size: int        — label font size (default 12)
      label_color   : str         — label text color (default matches qr_color)
      corner_radius : int         — round QR background corners (default 0)
    """
    try:
        size       = int(qr_cfg.get("size", 150))
        qr_color   = qr_cfg.get("qr_color",  "#000000")
        bg_color   = qr_cfg.get("bg_color",  "#FFFFFF")
        border     = int(qr_cfg.get("border", 2))
        ec         = qr_cfg.get("error_correction", "H")
        label      = qr_cfg.get("label", "")
        lbl_size   = int(qr_cfg.get("label_font_size", 12))
        lbl_color  = qr_cfg.get("label_color", qr_color)
        radius     = int(qr_cfg.get("corner_radius", 0))
        cx, cy     = int(qr_cfg["position"][0]), int(qr_cfg["position"][1])

        # Generate QR image
        qr_img = generate_qr_image(url, size, qr_color, bg_color, ec, border)

        # Apply rounded corners if requested
        if radius > 0 and str(bg_color).lower() not in ("transparent","none",""):
            mask = Image.new("L", (size, size), 0)
            from PIL import ImageDraw as _ID2
            md = _ID2.Draw(mask)
            md.rounded_rectangle((0, 0, size, size), radius=radius, fill=255)
            qr_img.putalpha(mask)

        # Composite QR onto certificate
        base  = cert_img.convert("RGBA")
        qr_x  = cx - size // 2
        qr_y  = cy - size // 2
        base.paste(qr_img, (qr_x, qr_y), qr_img)
        result = base.convert("RGB")

        # Draw label text below QR if provided
        if label.strip():
            draw  = ImageDraw.Draw(result)
            try:
                font = ImageFont.truetype("arial.ttf", lbl_size)
            except:
                font = ImageFont.load_default()
            label_y = cy + size // 2 + 4
            draw_centered(draw, label.strip(), (cx, label_y + lbl_size // 2), font, lbl_color)

        return result

    except Exception as e:
        print(f"QR placement error: {e}")
        return cert_img


def make_pdf_in_memory(image, links=None):
    """Convert a PIL image to PDF bytes in memory, with optional hyperlinks."""
    # Step 1: image → temp PDF bytes
    img_buf = io.BytesIO()
    image.convert("RGB").save(img_buf, format="PDF")
    img_buf.seek(0)

    if not links:
        return img_buf.getvalue()

    # Step 2: overlay clickable links using ReportLab
    try:
        pw, ph = image.size
        packet = io.BytesIO()
        c = rl_canvas.Canvas(packet, pagesize=(pw, ph))
        for lnk in links:
            x, y  = lnk["position"]
            fs    = int(lnk.get("font_size", 12))
            rw    = max(80, fs * 6)
            rh    = max(14, int(fs * 1.6))
            x1, x2  = x - rw//2, x + rw//2
            y_pdf1  = ph - (y + rh//2)
            y_pdf2  = ph - (y - rh//2)
            c.linkURL(lnk["url"],
                      (float(x1), float(y_pdf1), float(x2), float(y_pdf2)),
                      relative=0, thickness=0)
        c.showPage(); c.save(); packet.seek(0)

        reader  = PdfReader(img_buf)
        writer  = PdfWriter()
        overlay = PdfReader(packet)
        page    = reader.pages[0]
        page.merge_page(overlay.pages[0])
        for p in reader.pages:
            writer.add_page(p)

        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception as e:
        print(f"PDF link overlay error: {e}")
        img_buf.seek(0)
        return img_buf.read()


# ─────────────────────────────────────────────
#  Routes — pages
# ─────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ─────────────────────────────────────────────
#  Routes — API
# ─────────────────────────────────────────────

@app.route("/api/session/new", methods=["POST"])
def new_session():
    sid = str(uuid.uuid4())[:8]
    sessions[sid] = {
        "template_path": None,
        "template_size": None,
        "csv_path":      None,
        "csv_columns":   [],
        "csv_rows":      0,
        # generated: list of {"name": str, "data": bytes}
        "generated":     [],
    }
    return jsonify({"session_id": sid})


@app.route("/api/upload/template", methods=["POST"])
def upload_template():
    sid  = request.form.get("session_id")
    file = request.files.get("file")
    if not sid or sid not in sessions or not file:
        return jsonify({"error": "Invalid request"}), 400

    path = UPLOAD_DIR / f"{sid}_template{Path(file.filename).suffix}"
    file.save(path)
    img  = Image.open(path)
    w, h = img.size
    sessions[sid]["template_path"] = str(path)
    sessions[sid]["template_size"] = [w, h]

    scale = min(1.0, 1200 / w)
    thumb = img.resize((int(w*scale), int(h*scale)), Image.Resampling.LANCZOS)
    buf   = io.BytesIO()
    thumb.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    return jsonify({"width": w, "height": h, "preview": b64, "preview_scale": scale})


@app.route("/api/upload/csv", methods=["POST"])
def upload_csv():
    sid  = request.form.get("session_id")
    file = request.files.get("file")
    if not sid or sid not in sessions or not file:
        return jsonify({"error": "Invalid request"}), 400

    path = UPLOAD_DIR / f"{sid}_data{Path(file.filename).suffix}"
    file.save(path)
    df   = pd.read_csv(path) if str(path).endswith(".csv") else pd.read_excel(path)
    cols = list(df.columns)
    sessions[sid]["csv_path"]    = str(path)
    sessions[sid]["csv_columns"] = cols
    sessions[sid]["csv_rows"]    = len(df)
    sample = df.head(5).fillna("").astype(str).to_dict(orient="records")
    return jsonify({"columns": cols, "rows": len(df), "sample": sample})


@app.route("/api/upload/font", methods=["POST"])
def upload_font():
    sid  = request.form.get("session_id")
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file"}), 400
    path = FONT_DIR / f"{sid}_{file.filename}"
    file.save(path)
    b64  = base64.b64encode(path.read_bytes()).decode()
    return jsonify({"font_name": file.filename, "font_b64": b64})


@app.route("/api/preview", methods=["POST"])
def preview():
    data = request.json
    sid  = data.get("session_id")
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid session"}), 400
    sess = sessions[sid]
    if not sess["template_path"]:
        return jsonify({"error": "No template"}), 400

    img   = Image.open(sess["template_path"]).copy()
    draw  = ImageDraw.Draw(img)
    row_data = {}

    if sess["csv_path"]:
        df = pd.read_csv(sess["csv_path"])              if sess["csv_path"].endswith(".csv") else pd.read_excel(sess["csv_path"])
        row_index = int(data.get("row_index", 0))
        if len(df) > row_index:
            row_data = df.iloc[row_index].fillna("").astype(str).to_dict()


    # Photo layers in preview
    session_photos = sess.get("photos", {})
    for pl in data.get("photo_layers", []):
        if not pl.get("position"): continue
        col = pl.get("csv_column", "")
        filename = row_data.get(col, "")
        photo_bytes = session_photos.get(filename)
        if not photo_bytes and session_photos:
            photo_bytes = next(iter(session_photos.values()))
        if photo_bytes:
            img = place_photo_on_cert(img, photo_bytes, pl)

    # QR code layers in preview
    for ql in data.get("qr_layers", []):
        if not ql.get("position"): continue
        col = ql.get("csv_column", "")
        url = row_data.get(col, "").strip() or ql.get("sample_url", "https://customflow.in")
        if url and url.lower() != "nan":
            img = place_qr_on_cert(img, url, ql)

    draw = ImageDraw.Draw(img)  # recreate draw after compositing

    # Redraw text fields on top
    for fd in data.get("fields", []):
        if not fd.get("position"): continue
        text = row_data.get(fd.get("csv_column",""), fd.get("sample_text","SAMPLE"))
        if not text or text.lower() == "nan": text = fd.get("sample_text","SAMPLE")
        draw_centered(draw, text, fd["position"],
                      get_font(fd.get("font_b64"), int(fd.get("font_size",50))),
                      fd.get("font_color","#000000"))

    verif = data.get("verification", {})
    if verif.get("enabled") and verif.get("position") and verif.get("uid_col"):
        uid_val = row_data.get(verif["uid_col"], "SAMPLE-UID")
        draw_centered(draw, f"Verification ID: {uid_val}", verif["position"],
                      get_font(None, max(8, int(verif.get("font_size", 14)))), "#0055EE")

    iw, ih = img.size
    scale  = min(1.0, 1200 / iw)
    thumb  = img.resize((int(iw*scale), int(ih*scale)), Image.Resampling.LANCZOS)
    buf    = io.BytesIO()
    thumb.save(buf, format="PNG")
    return jsonify({"preview": base64.b64encode(buf.getvalue()).decode(),
                    "preview_scale": scale})



# ── Photo folder routes ──────────────────────────────────────────────────

@app.route("/api/upload/photos", methods=["POST"])
def upload_photos():
    """Accept multiple photo files and store them in memory under session."""
    sid   = request.form.get("session_id")
    files = request.files.getlist("files")
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid session"}), 400

    stored = {}
    for f in files:
        fname = f.filename
        stored[fname] = f.read()   # raw bytes keyed by filename

    sessions[sid]["photos"] = sessions[sid].get("photos", {})
    sessions[sid]["photos"].update(stored)
    return jsonify({"uploaded": list(stored.keys()), "total": len(sessions[sid]["photos"])})


@app.route("/api/photos/list/<sid>")
def list_photos(sid):
    sess = sessions.get(sid, {})
    photos = sess.get("photos", {})
    return jsonify({"files": list(photos.keys()), "total": len(photos)})


@app.route("/api/photos/preview/<sid>/<path:fname>")
def preview_photo(sid, fname):
    """Return a small base64 preview of a stored photo."""
    sess = sessions.get(sid, {})
    photos = sess.get("photos", {})
    if fname not in photos:
        return jsonify({"error": "Not found"}), 404
    try:
        img = Image.open(io.BytesIO(photos[fname])).convert("RGB")
        img.thumbnail((120, 120))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return jsonify({"preview": b64})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Generate — stores PDFs as in-memory bytes ──────────────────────────

@app.route("/api/generate", methods=["POST"])
def generate():
    data = request.json
    sid  = data.get("session_id")
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid session"}), 400
    sess = sessions[sid]
    if not sess["template_path"] or not sess["csv_path"]:
        return jsonify({"error": "Missing template or CSV"}), 400

    generation_progress[sid] = {"total":0, "done":0, "status":"starting", "error":None}
    threading.Thread(target=_generate_worker, args=(sid, data), daemon=True).start()
    return jsonify({"started": True})


def _generate_worker(sid, data):
    prog = generation_progress[sid]
    sess = sessions[sid]
    try:
        fields    = data.get("fields", [])
        verif     = data.get("verification", {})
        email_cfg = data.get("email", {})

        df = pd.read_csv(sess["csv_path"])              if sess["csv_path"].endswith(".csv") else pd.read_excel(sess["csv_path"])
        total = len(df)
        prog["total"]  = total
        prog["status"] = "generating"
        sess["generated"] = []          # list of {"name": str, "data": bytes}

        template_img  = Image.open(sess["template_path"])
        email_results = {"sent": 0, "failed": 0}

        photo_layers = data.get("photo_layers", [])
        session_photos = sess.get("photos", {})

        for idx, row in df.iterrows():
            cert     = template_img.copy()
            row_dict = row.fillna("").astype(str).to_dict()
            recipient_name = ""

            # ── 1. Paste photo layers FIRST (under text) ──
            for pl in photo_layers:
                if not pl.get("position"): continue
                col      = pl.get("csv_column", "")
                filename = row_dict.get(col, "").strip()
                if not filename: continue

                # Try exact match then case-insensitive match
                photo_bytes = session_photos.get(filename)
                if not photo_bytes:
                    for k, v in session_photos.items():
                        if k.lower() == filename.lower() or \
                           Path(k).stem.lower() == Path(filename).stem.lower():
                            photo_bytes = v
                            break

                if photo_bytes:
                    cert = place_photo_on_cert(cert, photo_bytes, pl)

            # ── 2. QR code layers (under text, over photos) ──
            qr_layers = data.get("qr_layers", [])
            for ql in qr_layers:
                if not ql.get("position"): continue
                col = ql.get("csv_column", "")
                url = row_dict.get(col, "").strip()
                if url and url.lower() != "nan":
                    cert = place_qr_on_cert(cert, url, ql)

            draw = ImageDraw.Draw(cert)

            for fd in fields:
                if not fd.get("position"): continue
                col = fd.get("csv_column", "")
                val = row_dict.get(col, "").strip() or "N/A"
                if fd.get("type","").lower() == "name": recipient_name = val
                draw_centered(draw, val, fd["position"],
                              get_font(fd.get("font_b64"), int(fd.get("font_size", 50))),
                              fd.get("font_color", "#000000"))

            # Verification overlay
            verify_url = None
            if verif.get("enabled") and verif.get("position") and verif.get("uid_col"):
                uid_val = row_dict.get(verif["uid_col"], "").strip()
                if uid_val and uid_val.lower() != "nan":
                    draw_centered(draw, f"Verification ID: {uid_val}", verif["position"],
                                  get_font(None, max(8, int(verif.get("font_size", 14)))),
                                  "#0055EE")
                    verify_url = f"https://avishkaar.co/s3_virtual/verify.php?uid={uid_val}"

            # Build links list
            links = [{"position": fd["position"], "url": fd["link_url"],
                      "font_size": fd.get("font_size", 12)}
                     for fd in fields if fd.get("link_url") and fd.get("position")]
            if verify_url:
                links.append({"position": verif["position"], "url": verify_url,
                               "font_size": verif.get("font_size", 14)})

            # Determine export format (pdf / png / jpg)
            export_fmt = data.get("export_format", "pdf").lower().strip()
            if export_fmt not in ("pdf", "png", "jpg", "jpeg"):
                export_fmt = "pdf"

            # Build filename
            base_name = recipient_name or row_dict.get(df.columns[0], f"cert_{idx+1}")
            safe      = "".join(c for c in base_name if c.isalnum() or c in " _")
            safe      = safe.replace(" ", "_")[:50] or f"cert_{idx+1}"
            ext       = "jpg" if export_fmt in ("jpg","jpeg") else export_fmt
            filename  = f"{safe}_{idx+1}.{ext}"

            # Generate file in memory according to chosen format
            if export_fmt == "pdf":
                file_bytes = make_pdf_in_memory(cert, links if links else None)
                mime       = "application/pdf"
            elif export_fmt in ("jpg", "jpeg"):
                img_buf = io.BytesIO()
                cert.convert("RGB").save(img_buf, format="JPEG", quality=95)
                file_bytes = img_buf.getvalue()
                mime       = "image/jpeg"
            else:  # png
                img_buf = io.BytesIO()
                cert.save(img_buf, format="PNG")
                file_bytes = img_buf.getvalue()
                mime       = "image/png"

            sess["generated"].append({"name": filename, "data": file_bytes, "mime": mime})

            # Send email if enabled
            if email_cfg.get("enabled") and email_cfg.get("url") and email_cfg.get("col"):
                rec_email = row_dict.get(email_cfg["col"], "").strip()
                if "@" in rec_email:
                    try:
                        payload = {
                            "to":             rec_email,
                            "subject":        email_cfg.get("subject", "Your Certificate"),
                            "message":        email_cfg.get("message","").replace("{Name}", recipient_name),
                            "attachmentData": base64.b64encode(file_bytes).decode(),
                            "attachmentName": filename,
                        }
                        r = http_requests.post(email_cfg["url"], json=payload, timeout=30)
                        if r.status_code == 200 and r.json().get("success"):
                            email_results["sent"] += 1
                        else:
                            email_results["failed"] += 1
                    except:
                        email_results["failed"] += 1

            prog["done"] = idx + 1

        prog["status"]        = "done"
        prog["email_results"] = email_results

    except Exception as e:
        prog["status"] = "error"
        prog["error"]  = str(e)


@app.route("/api/progress/<sid>")
def progress(sid):
    return jsonify(generation_progress.get(sid, {"status": "idle"}))


# ── Download routes — stream from memory ────────────────────────────────

@app.route("/api/download/zip/<sid>")
def download_zip(sid):
    sess = sessions.get(sid)
    if not sess or not sess.get("generated"):
        return jsonify({"error": "Nothing to download"}), 404

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in sess["generated"]:
            zf.writestr(item["name"], item["data"])
    buf.seek(0)
    return send_file(buf, mimetype="application/zip",
                     as_attachment=True, download_name="certificates.zip")


@app.route("/api/download/single/<sid>/<int:idx>")
def download_single(sid, idx):
    sess = sessions.get(sid)
    if not sess or idx >= len(sess.get("generated", [])):
        return jsonify({"error": "Not found"}), 404
    item = sess["generated"][idx]
    buf  = io.BytesIO(item["data"])
    mime = item.get("mime", "application/pdf")
    return send_file(buf, mimetype=mime,
                     as_attachment=True, download_name=item["name"])


@app.route("/api/generated/list/<sid>")
def generated_list(sid):
    sess = sessions.get(sid)
    if not sess:
        return jsonify({"error": "Invalid session"}), 400
    items = [{"name": g["name"], "index": i}
             for i, g in enumerate(sess.get("generated", []))]
    return jsonify({"files": items, "total": len(items)})


# ── Template config save / load ─────────────────────────────────────────

@app.route("/api/template-config/save/<sid>", methods=["GET"])
def save_template_config(sid):
    """Return the current field config as a downloadable JSON file."""
    sess = sessions.get(sid)
    if not sess:
        return jsonify({"error": "Invalid session"}), 400

    config = {
        "version":      "1.0",
        "saved_at":     datetime.now().isoformat(),
        "template_name": Path(sess["template_path"]).name if sess["template_path"] else "",
        "template_size": sess.get("template_size"),
        "fields":        sessions[sid].get("config_fields", []),
        "verification":  sessions[sid].get("config_verif", {}),
    }
    buf = io.BytesIO(json.dumps(config, indent=2).encode())
    buf.seek(0)
    return send_file(buf, mimetype="application/json",
                     as_attachment=True, download_name="customflow_template.json")


@app.route("/api/template-config/store", methods=["POST"])
def store_template_config():
    """Store field config in session so it can be downloaded later."""
    data = request.json
    sid  = data.get("session_id")
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid session"}), 400
    sessions[sid]["config_fields"] = data.get("fields", [])
    sessions[sid]["config_verif"]  = data.get("verification", {})
    return jsonify({"stored": True})


if __name__ == "__main__":
    print("\n  ┌────────────────────────────────────────┐")
    print("  │  CustomFlow — Certificate Generator     │")
    print("  │  Open: http://127.0.0.1:5050            │")
    print("  └────────────────────────────────────────┘\n")
    app.run(host="0.0.0.0", port=5050, debug=False)