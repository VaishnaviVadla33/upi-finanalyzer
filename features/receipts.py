"""Add receipt: the page, reading an uploaded picture, and choosing which reader to use."""
import os
import re

import pytesseract
from flask import jsonify, redirect, render_template, request, session, url_for
from PIL import Image

from features.receipt_readers import (
    categorise, empty_transaction, gemini_available, GeminiError, neural_available, read_with_gemini, read_with_layout,
    read_with_neural,
)
from shared.server import app, is_demo, login_required, problem


# ═══ Choosing how to read ════════════════════════════════════════════════════════════════════════════════════════

NEEDED = ("name", "amount", "payment_type", "date", "time")


def read_with_both(image):
    return combine(read_with_layout(image), read_with_neural(image))


def read_automatically(image, allow_cloud=False):
    """Start with the fastest method and move to a stronger one only when something is missing."""
    details = read_with_layout(image)
    if is_complete(details):
        return details
    if neural_available():
        details = combine(details, read_with_neural(image))
        if is_complete(details):
            return details
    if allow_cloud and gemini_available():
        try:
            details = fill_gaps(details, read_with_gemini(image))
        except GeminiError as error:
            details["note"] = str(error)  # keep what the local methods found
    return details


def is_complete(details):
    return all(details[field] for field in NEEDED)


def combine(layout, neural):
    """Keep what both methods agree on, and leave a field blank when they disagree."""
    result = {field: neural[field] or layout[field] for field in neural}
    for field in ("amount", "payment_type", "utr"):
        if layout[field] and neural[field] and layout[field] != neural[field]:
            result[field] = ""
    if layout["date"] and neural["date"] and (layout["date"], layout["time"]) != (neural["date"], neural["time"]):
        result["date"] = result["time"] = ""
    # The neural reader is better at letters, Tesseract at spaces between words
    if letters(layout["name"]) == letters(neural["name"]):
        result["name"] = layout["name"]
    result["payee_type"] = categorise(result["name"])
    if result["payee_type"] == "Other":
        result["payee_type"] = layout["payee_type"]
    return result


def fill_gaps(local, cloud):
    """Fill missing fields from the cloud answer. A different amount means neither can be trusted."""
    result = {field: local[field] or cloud[field] for field in cloud}
    if local["amount"] and cloud["amount"] and local["amount"] != cloud["amount"]:
        result["amount"] = ""
    if local["payee_type"] == "Other":
        result["payee_type"] = cloud["payee_type"]
    return result


def letters(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


METHODS = {
    "auto": "Automatic (recommended)",
    "layout": "Fast: layout rules + Tesseract",
    "neural": "Neural network: RapidOCR",
    "both": "Double check: compares both",
    "gemini": "Cloud AI: Google Gemini",
}


def available_methods():
    """Return {key: label} for the methods that can run with this setup."""
    missing = set()
    if not neural_available():
        missing |= {"neural", "both"}
    if not gemini_available():
        missing.add("gemini")
    return {key: label for key, label in METHODS.items() if key not in missing}


def read_image(image, method, allow_cloud):
    if method == "gemini":
        if not allow_cloud:
            raise GeminiError("Tick the box to allow sending this screenshot to Google.")
        return read_with_gemini(image)
    if method == "auto":
        return read_automatically(image, allow_cloud)
    return {"layout": read_with_layout, "neural": read_with_neural, "both": read_with_both}[method](image)


def extract_transaction_details(file, method="auto", allow_cloud=False):
    """
    Return the details found in an uploaded image. Unreadable fields stay blank.

    An optional "note" explains anything the person should know or check.
    """
    if method not in available_methods():
        method = "auto"
    try:
        details = read_image(Image.open(file.stream), method, allow_cloud)
    except GeminiError as error:
        details = dict(empty_transaction(), note=str(error))
    except Exception as error:
        # Receipt contents are private, so log only the type of failure
        print(f"Receipt could not be read: {type(error).__name__}")
        details = empty_transaction()
    if details["status"]:
        details["note"] = (f"This payment {'failed' if details['status'] == 'failed' else 'is still pending'}. "
                           "Add it only if the money left your account and has not come back.")
    if not details["payment_type"]:
        details["payment_type"] = "debit"  # the form needs a value, so ask the person to check it
        if "note" not in details:
            details["note"] = "Check whether this money was sent or received."
    return details


# ═══ Pages and requests ══════════════════════════════════════════════════════════════════════════════════════════


def configure_tesseract():
    """Configure Tesseract OCR path for different environments"""
    # Set environment variable for tessdata
    possible_tessdata_paths = [
        '/usr/share/tesseract-ocr/4.00/tessdata/',
        '/usr/share/tesseract-ocr/5/tessdata/',
        '/usr/share/tessdata/',
        '/usr/local/share/tessdata/',
    ]
    
    for tessdata_path in possible_tessdata_paths:
        if os.path.exists(tessdata_path):
            os.environ['TESSDATA_PREFIX'] = tessdata_path
            print(f"✅ Set TESSDATA_PREFIX to: {tessdata_path}")
            break
    else:
        print("❌ No tessdata directory found")
    
    paths = [
        '/usr/bin/tesseract',  # Docker/Linux (production)
        'tesseract',  # System PATH
        r'C:\Program Files\Tesseract-OCR\tesseract.exe',  # Windows
        r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',  # Windows x86
        r'C:\Users\{}\AppData\Local\Tesseract-OCR\tesseract.exe'.format(os.getenv('USERNAME', '')),  # Windows local
    ]
    
    for p in paths:
        if os.path.exists(p) or p == 'tesseract':
            pytesseract.pytesseract.tesseract_cmd = p
            print(f"✅ Tesseract configured at: {p}")
            
            # Test Tesseract configuration
            try:
                version = pytesseract.get_tesseract_version()
                print(f"✅ Tesseract version: {version}")
                
                # Test language availability
                langs = pytesseract.get_languages()
                print(f"✅ Available languages: {langs}")
                
                if 'eng' in langs:
                    print("✅ English language data available")
                else:
                    print("❌ English language data NOT available")
                    
            except Exception as e:
                print(f"❌ Tesseract test failed: {e}")
            
            return
    
    print("❌ Tesseract not found in any expected location")
    # Try to find tesseract in PATH
    import shutil
    tesseract_path = shutil.which('tesseract')
    if tesseract_path:
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
        print(f"✅ Tesseract found in PATH: {tesseract_path}")
    else:
        print("❌ Tesseract not found in PATH either")


configure_tesseract()


@app.route('/upload')
@login_required
def upload_page():
    return render_template('receipts.html',
                           ocr_methods=available_methods(),
                           cloud_available=gemini_available() and not is_demo(),
                           user_name=session.get('user_name'),
                           active_page='upload')


@app.route('/upload/shared', methods=['POST'])
def shared_receipts():
    """Receipts shared from PhonePe are taken by sw.js before they get here, so this is only reached when it is not running."""
    return redirect(url_for('upload_page') + '#share-failed', 303)


@app.route('/upload-bulk')
def upload_bulk_page():
    return redirect(url_for('upload_page'))


@app.route('/api/upload', methods=['POST'])
@login_required
def upload_transaction():
    try:
        file = request.files.get('file') or request.files.get('image')
        if not file or file.filename == '':
            return jsonify({'success': False, 'message': 'No file uploaded.'})
        extracted = extract_transaction_details(
            file,
            method=request.form.get('method', 'auto'),
            # The demo is open to anyone, so it must not spend the owner's Gemini quota
            allow_cloud=request.form.get('allow_cloud') == 'true' and not is_demo(),
        )
        return jsonify({'success': True, 'message': 'File processed.', 'data': extracted})
    except Exception as e:
        return problem(e)
