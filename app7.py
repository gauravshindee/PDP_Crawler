# app.py
# ------------------------------
# Product Detail Page (PDP) Crawler → Structured TXT + Images → ZIP download
# UI: Streamlit with progress bar + status log
# ------------------------------

import os
import io
import re
import json
import time
import zipfile
import shutil
import tempfile
import base64
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, NavigableString, Comment

import streamlit as st

# Optional: OpenAI (requires OPENAI_API_KEY in environment). If missing, app still runs and skips AI step.
try:
    from openai import OpenAI
    _OPENAI_AVAILABLE = True
except Exception:
    _OPENAI_AVAILABLE = False

# Optional: Playwright for JS-heavy pages / anti-bot 403s
try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_AVAILABLE = True
except Exception:
    _PLAYWRIGHT_AVAILABLE = False

# ------------------------------
# Helpers & Config
# ------------------------------
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

VISIBLE_DISPLAY_TAGS = {
    "p","span","h1","h2","h3","h4","h5","h6","li","strong","em","b","i","label","td","th","a","div","section","article","figcaption"
}

REMOVE_CONTAINERS_BY_ID_OR_CLASS = {
    "cookie","cookies","gdpr","consent","newsletter","subscribe","popup","modal","banner","ads","ad","advert","breadcrumb","breadcrumbs","nav","navbar","footer","pagination"
}

IMG_EXT_WHITELIST = {".png",".jpg",".jpeg",".webp",".gif"}

# ------------------------------
# Core utilities
# ------------------------------

def is_probably_visible(node):
    """Hardened visibility check: safely handle non-Tag nodes (Doctype, None, etc.)."""
    from bs4.element import Tag, NavigableString, Comment
    if node is None:
        return False
    if isinstance(node, Comment):
        return False
    if isinstance(node, NavigableString):
        text = str(node).strip()
        return len(text) > 0
    # Non-tag nodes (like Doctype) → not visible
    if not isinstance(node, Tag):
        return False

    name = (getattr(node, "name", "") or "").lower()
    if name in {"script","style","noscript","template","source"}:
        return False

    # Skip hidden via common attributes
    style = (node.get("style") or "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return False

    # Skip typical non-content containers by class/id
    cid = (node.get("id") or "").lower()
    if cid and any(k in cid for k in REMOVE_CONTAINERS_BY_ID_OR_CLASS):
        return False
    cls = " ".join((node.get("class") or [])).lower()
    if cls and any(k in cls for k in REMOVE_CONTAINERS_BY_ID_OR_CLASS):
        return False
    return True


def extract_visible_text(html):
    soup = BeautifulSoup(html, "lxml")

    # Remove obvious non-content
    for tag in soup(["script", "style", "noscript", "template", "svg", "source", "picture", "video", "audio"]):
        try:
            tag.decompose()
        except Exception:
            pass

    # Guarded cleanup (don’t die on weird nodes)
    # Convert to list to avoid modification during iteration issues
    for tag in list(soup.find_all(True)):
        try:
            if not is_probably_visible(tag):
                tag.decompose()
        except Exception:
            continue

    texts = []
    # Only iterate over the tags we generally want to display text from
    for tag in soup.find_all(VISIBLE_DISPLAY_TAGS):
        try:
            # Get text from tag and its children
            txt = tag.get_text(separator=" ", strip=True)
        except Exception:
            continue
        if txt:
            texts.append(txt)

    # Deduplicate while preserving order and filter for minimum length
    seen = set()
    unique_texts = []
    for t in texts:
        # Simple length filter to remove noise like a single character '•'
        if len(t) > 1 and t not in seen:
            seen.add(t)
            unique_texts.append(t)
    return "\n".join(unique_texts)


def absolutize_url(base, link):
    try:
        return urljoin(base, link)
    except Exception:
        return link


def filename_from_url(url):
    path = urlparse(url).path
    name = os.path.basename(path) or "image"
    # Basic sanitization, allow dots for extensions
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name or "image"


def looks_like_image(url):
    path = urlparse(url).path.lower()
    _, ext = os.path.splitext(path)
    if ext in IMG_EXT_WHITELIST:
        return True
    # allow images without extension if typical CDN query params are present
    return any(k in url.lower() for k in ["format=","image","img","media","/images/"])


def fetch_url(url, timeout=25):
    """Standard requests fetch with common retail headers and basic retry."""
    last_exc = None
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_exc = e
            time.sleep(0.6)
    if last_exc:
        raise last_exc


def fetch_rendered_html(url, timeout=60, wait_selector=None, click_consent=True):
    """Use Playwright (if available) to render JS-heavy pages and bypass some 403s.
    
    CRITICAL UPDATE: Includes anti-bot evasion and more robust content waiting.
    
    Returns (html, final_url)
    """
    if not _PLAYWRIGHT_AVAILABLE:
        raise RuntimeError("Playwright not installed. Run: pip install playwright && playwright install chromium")
    
    GLOBAL_TIMEOUT_MS = timeout * 1000 # Use 60 seconds default max
    
    # Selector for the Product Title (most reliable essential element)
    PRODUCT_TITLE_SELECTOR = "h1" 

    with sync_playwright() as p:
        # Launch browser 
        browser = p.chromium.launch(headless=True) 
        try:
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                locale="en-GB",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            
            page.set_extra_http_headers({k: v for k, v in HEADERS.items() if k.lower() != "user-agent"})
            
            # --- CRITICAL CHANGE 1: Anti-Bot Evasion ---
            # Inject JS to mask the automation signature (navigator.webdriver)
            page.evaluate("() => { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); }")
            
            # --- CRITICAL CHANGE 2: Use domcontentloaded for faster initial navigation ---
            # This loads the HTML structure quickly, avoiding the anti-bot delay triggered by 'networkidle'
            page.goto(url, wait_until="domcontentloaded", timeout=GLOBAL_TIMEOUT_MS) 
            
            # Consent Clicks (using try/except for robustness)
            if click_consent:
                # Add a wait for the consent dialog to appear before trying to click
                try:
                    # Wait up to 10s for the cookie banner to appear
                    page.wait_for_selector('button:has-text("Alle akzeptieren"), #onetrust-accept-btn-handler', timeout=10000)
                except:
                    pass
                
                # Click the consent button
                for sel in [
                    'button:has-text("Alle akzeptieren")',
                    '#onetrust-accept-btn-handler',
                    'button:has-text("Accept all")',
                ]:
                    try:
                        if page.locator(sel).first.is_visible(timeout=500):
                            page.locator(sel).first.click()
                            # Short pause after click to allow the modal to disappear
                            page.wait_for_timeout(500)
                            break
                    except Exception:
                        pass
            
            # --- CRITICAL CHANGE 3: Wait for Core Content ---
            try:
                # Wait for the H1 selector to be visible for 25 seconds
                # Adding 'body' as a second wait strategy in case H1 is delayed
                page.wait_for_selector(f"{PRODUCT_TITLE_SELECTOR}, body", state="visible", timeout=25000)
            except Exception:
                 # If essential content doesn't appear after a substantial wait, proceed anyway
                 pass 

            # CRITICAL CHANGE 4: Final pause to allow images/async content to load
            page.wait_for_timeout(4000) 

            html = page.content()
            final_url = page.url
            
            return html, final_url

        finally:
            if 'browser' in locals() and browser:
                browser.close()


def extract_images(html, base_url):
    """
    Extracts image URLs from various sources including standard tags, srcset, 
    meta tags, and common lazy-loading attributes (data-src, data-srcset).
    """
    soup = BeautifulSoup(html, "lxml")
    img_urls = []
    
    # Standard and lazy-loaded attributes to check
    IMG_ATTRS = ["src", "srcset", "data-src", "data-srcset", "data-original", "data-base-src", "data-thumb"]

    # 1. <img>, <source>, and other tags (e.g., div with background data)
    for tag in soup.find_all(["img", "source", "picture"]):
        for attr in IMG_ATTRS:
            link = tag.get(attr)
            if link:
                # Handle srcset/data-srcset (extracting the largest/last URL)
                if 'srcset' in attr:
                    candidates = [c.strip().split(" ")[0] for c in link.split(",") if c.strip()]
                    if candidates:
                        # Pick the largest/last candidate
                        best = absolutize_url(base_url, candidates[-1])
                        if looks_like_image(best):
                            img_urls.append(best)
                else: # Handle single URL attributes
                    src_abs = absolutize_url(base_url, link)
                    if looks_like_image(src_abs):
                        img_urls.append(src_abs)
                        
    # 2. OpenGraph/Twitter card (meta tags)
    for prop in ["og:image","twitter:image","og:image:secure_url"]:
        # Find by 'property' attribute
        for tag in soup.find_all("meta", attrs={"property": prop}):
            content = tag.get("content")
            if content:
                img_urls.append(absolutize_url(base_url, content))
        # Find by 'name' attribute
        for tag in soup.find_all("meta", attrs={"name": prop}):
            content = tag.get("content")
            if content:
                img_urls.append(absolutize_url(base_url, content))
                
    # 3. De-duplication and cleanup
    dedup = []
    seen = set()
    for u in img_urls:
        # Remove common query strings for better deduplication
        u_clean = u.split('?')[0].split('#')[0]
        if u_clean not in seen:
            seen.add(u_clean)
            dedup.append(u)
            
    return dedup

# ------------------------------
# NEW AI VISION UTILITIES
# ------------------------------

def encode_image_to_base64(image_path):
    """Encodes a local image file to a base64 string for the OpenAI API."""
    # Ensure image is not an SVG (which causes issues with the base64/jpeg type assumption)
    if image_path.lower().endswith('.svg'):
        # For simplicity in this script, we skip SVGs in the classification loop
        # as they are almost certainly 'Icons' anyway.
        return None
        
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")

def classify_images_with_openai(temp_image_dir, file_list, st_log_callback, model="gpt-4o"):
    """
    Uses an OpenAI Vision model to classify images into Product_Images, Icons, or Others.
    Returns a dictionary mapping filename to its classification category.
    """
    if not _OPENAI_AVAILABLE or not os.getenv("OPENAI_API_KEY"):
        return {}, "OpenAI API not available or key missing. Skipping image classification."

    # NOTE: Vision requires a powerful model (gpt-4o, gpt-4-turbo)
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    results = {}
    
    # Batch classification for efficiency (limit number of images per API call)
    BATCH_SIZE = 10 
    
    for i in range(0, len(file_list), BATCH_SIZE):
        batch = file_list[i:i + BATCH_SIZE]
        
        # Filter out SVGs before encoding
        image_batch = [f for f in batch if not f.lower().endswith('.svg')]
        svg_batch = [f for f in batch if f.lower().endswith('.svg')]

        # Pre-classify SVGs as Icons
        for svg in svg_batch:
            results[svg] = "Icons"
            
        if not image_batch:
            continue
            
        st_log_callback(f"Classifying batch {i//BATCH_SIZE + 1} ({len(image_batch)} images)...", level="info")
        
        messages = [
            {"role": "system", "content": (
                "You are an expert image classifier for e-commerce Product Detail Pages (PDPs). "
                "For each image provided, classify it into one of three categories: "
                "'Product_Images' (main product views, lifestyle shots, zoomed features), "
                "'Icons' (small graphic elements, logos, shipping icons, social media icons, badges), "
                "'Others' (non-product background images, charts, unrelated banners, complex infographics). "
                "Your output MUST be a STRICT JSON object mapping the provided filename to its assigned category."
            )}
        ]

        # Construct the user message with images
        user_content = []
        for filename in image_batch:
            full_path = os.path.join(temp_image_dir, filename)
            base64_image = encode_image_to_base64(full_path)
            
            # The base64 function should always return a string for non-SVGs
            if base64_image: 
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{base64_image}", "detail": "low"}
                })
                user_content.append({"type": "text", "text": f"File: {filename}"})

        # Skip if no images could be encoded
        if not user_content:
             continue
             
        messages.append({"role": "user", "content": user_content})

        try:
            resp = client.chat.completions.create(
                model=model, 
                temperature=0.1,
                messages=messages,
                response_format={"type": "json_object"},
            )
            content = resp.choices[0].message.content
            # Clean and parse JSON
            content = content.strip().lstrip('json').rstrip('\n').strip()
            batch_results = json.loads(content)
            results.update(batch_results)

        except Exception as e:
            # On error, classify the remaining images in the batch as 'Others'
            for filename in image_batch:
                results[filename] = "Others"
            st_log_callback(f"OpenAI Vision error in batch {i//BATCH_SIZE + 1}: {e}", level="error")


    # Simple cleanup/validation
    final_results = {}
    for filename, category in results.items():
         # Normalize category name and ensure it is one of the three options
         cat_norm = str(category).strip().title()
         if "Product" in cat_norm:
              final_results[filename] = "Product_Images"
         elif "Icon" in cat_norm:
              final_results[filename] = "Icons"
         else:
              final_results[filename] = "Others"
              
    return final_results, None


def run_openai_structuring(plain_text, page_url, model="gpt-4o-mini"):
    if not _OPENAI_AVAILABLE:
        return None, "OpenAI SDK not installed. Skipping AI structuring."
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None, "OPENAI_API_KEY not set. Skipping AI structuring."
    client = OpenAI(api_key=api_key)

    # System + user prompt to force JSON output with our schema
    system_msg = (
        "You are an e‑commerce PDP information organizer. "
        "Extract fields ONLY from the provided page text. "
        "If a field is missing or cannot be confidently found, return an empty string/object/list. "
        "Your output MUST be STRICT JSON."
    )

    user_prompt = f"""
    URL: {page_url}

    Using ONLY the provided text below (it is what a user would see), identify:
    - Brand_Name (The official name of the manufacturer/brand)
    - Product_title (The short, descriptive name of the product)
    - Brand_name_plus_product_name (A concatenation of Brand Name and Product Title)
    - Price (The most prominent selling price, include currency symbol if present, e.g., '$19.99')
    - Product_description (A marketing copy summary of the product, 2-4 sentences max)
    - Technical_specifications (Key-value pairs of specs, e.g., Color, Weight, Dimensions, Material)
    - Other (Any relevant remaining info: shipping, returns, availability, ratings, variants, breadcrumbs, etc., formatted as a list of strings)

    Return STRICT JSON with keys exactly:
    {{
      "Brand_Name": "",
      "Product_title": "",
      "Brand_name_plus_product_name": "",
      "Price": "",
      "Product_description": "",
      "Technical_specifications": {{ }},
      "Other": []
    }}

    Page Text Start
    ----------------
    {plain_text}
    ----------------
    Page Text End
    """

    try:
        resp = client.chat.completions.create(
            model=model,
            temperature=0.2,
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
        )
        content = resp.choices[0].message.content
        # FIX: Ensure content is clean and parsable (fixed SyntaxError previously)
        content = content.strip().lstrip('json').rstrip('\n').strip()
        data = json.loads(content)
        # Simple schema validation (check for main keys)
        if not all(k in data for k in ["Brand_Name", "Product_title", "Price"]):
             return None, "AI returned JSON but missing critical fields (Brand/Title/Price)."
        return data, None
    except Exception as e:
        return None, f"OpenAI error: {e}"


def render_structured_txt(data_dict):
    # Format exactly as requested
    lines = []
    lines.append("## PDP Structured Data")
    lines.append("--------------------------------------------------")
    lines.append(f"Brand_Name - {data_dict.get('Brand_Name', '')}")
    lines.append(f"Product_title - {data_dict.get('Product_title', '')}")
    lines.append(f"Brand_name + product name - {data_dict.get('Brand_name_plus_product_name', '')}")
    lines.append(f"Price - {data_dict.get('Price', '')}")
    lines.append("--------------------------------------------------")
    lines.append(f"Product description- {data_dict.get('Product_description', '')}")

    lines.append("\nTechnical specifications -")
    tech = data_dict.get('Technical_specifications', {})
    if tech and isinstance(tech, dict):
        for k, v in tech.items():
            lines.append(f"  - {k}: {v}")
    else:
        lines.append("  - (none)")

    lines.append("\nOther- [here you put the rest of the data which is relevant]")
    other = data_dict.get('Other', [])
    if other and isinstance(other, list):
        for item in other:
            # Handle potential nested dicts or just strings in 'Other'
            if isinstance(item, dict):
                for k, v in item.items():
                    lines.append(f"  - {k}: {v}")
            else:
                lines.append(f"  - {item}")
    else:
        lines.append("  - (none)")

    text = "\n".join(lines)
    return text


def create_zip_with_txt_and_images(structured_text, images, base_url, job_slug, st_log_callback):
    """Download images, classify, and create ZIP with sorted image folders."""
    # Use context manager for temporary directory cleanup
    with tempfile.TemporaryDirectory() as tmpdir:
        download_dir = os.path.join(tmpdir, "downloaded_images")
        os.makedirs(download_dir, exist_ok=True)
        
        # Mapping to store downloaded files: {original_url: local_path}
        downloaded_files = {}
        # List of names of files saved to disk
        saved_file_names = []

        # --- Sub-Stage 5.1: Download images (best-effort) ---
        st_log_callback("Downloading images locally for classification...", level="info")
        for idx, img_url in enumerate(images, start=1):
            try:
                abs_url = absolutize_url(base_url, img_url)
                r = fetch_url(abs_url, timeout=20)
                
                content_type = r.headers.get('Content-Type', '').lower()
                # Simple check to not download random files if link was wrong
                if not content_type.startswith('image/') and not looks_like_image(abs_url):
                    continue
                
                name = filename_from_url(abs_url)
                base_name, ext = os.path.splitext(name)
                # Fallback extension if missing 
                if not ext:
                    ext = "." + content_type.split('/')[-1].split(';')[0] if content_type.startswith('image/') else ".jpg"

                # Use a simple indexed name for local path to ensure uniqueness for classification
                out_name = f"{idx:03d}_{base_name}{ext}"
                out_path = os.path.join(download_dir, out_name)
                with open(out_path, "wb") as imgf:
                    imgf.write(r.content)
                
                downloaded_files[abs_url] = out_path
                saved_file_names.append(out_name)
                
            except Exception:
                continue
        
        saved_count = len(saved_file_names)
        st_log_callback(f"Downloaded {saved_count} image files. Starting AI classification...", level="info")


        # --- Sub-Stage 5.2: Classify images with AI ---
        classification_results, classification_note = classify_images_with_openai(
            download_dir, 
            saved_file_names, 
            st_log_callback=st_log_callback,
            model="gpt-4o" # Suggesting gpt-4o for best vision results
        )
        if classification_note:
            st_log_callback(f"Image Classification Error: {classification_note}", level="warn")
        else:
             st_log_callback(f"AI Classification complete for {len(classification_results)} images.", level="ok")


        # --- Sub-Stage 5.3: Build the ZIP structure and move files ---
        zip_root_dir = os.path.join(tmpdir, "PDP_ZIP_CONTENT")
        os.makedirs(zip_root_dir, exist_ok=True)

        # Create sub-folders inside the final image directory
        img_output_dir = os.path.join(zip_root_dir, "PDP_images")
        product_images_dir = os.path.join(img_output_dir, "Product_Images")
        icons_dir = os.path.join(img_output_dir, "Icons")
        others_dir = os.path.join(img_output_dir, "Others")
        
        for d in [product_images_dir, icons_dir, others_dir]:
            os.makedirs(d, exist_ok=True)

        # Save TXT
        txt_path = os.path.join(zip_root_dir, "pdp_data.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(structured_text)

        # Move downloaded files to their classified folders
        sorted_count = 0
        for filename in saved_file_names:
            # Default to 'Others' if not classified
            category = classification_results.get(filename, "Others") 
            src_path = os.path.join(download_dir, filename)
            
            if category == "Product_Images":
                dest_path = os.path.join(product_images_dir, filename)
            elif category == "Icons":
                dest_path = os.path.join(icons_dir, filename)
            else: # Defaults to 'Others'
                dest_path = os.path.join(others_dir, filename)
                
            if os.path.exists(src_path):
                 shutil.move(src_path, dest_path)
                 sorted_count += 1
        
        st_log_callback(f"Moved {sorted_count} files into sorted subfolders.", level="info")

        # Create the ZIP file
        mem = io.BytesIO()
        with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            # Add all contents of the root zip directory
            for root, _, files in os.walk(zip_root_dir):
                for f in files:
                    full = os.path.join(root, f)
                    arc = os.path.relpath(full, zip_root_dir)
                    zf.write(full, arcname=arc)
        mem.seek(0)
        
        return mem, sorted_count

# ------------------------------
# Streamlit UI
# ------------------------------
st.set_page_config(page_title="PDP Crawler → TXT + Images → ZIP", page_icon="🧩", layout="centered")

# Minimal styling for friendly UI/UX
st.markdown(
    """
    <style>
      .small-muted { color: #6b7280; font-size: 0.9rem; }
      .ok-badge { background: #10b98122; color: #065f46; padding: 4px 8px; border-radius: 999px; font-size: 0.8rem; }
      .warn-badge { background: #f59e0b22; color: #78350f; padding: 4px 8px; border-radius: 999px; font-size: 0.8rem; }
      .err-badge { background: #ef444422; color: #7f1d1d; padding: 4px 8px; border-radius: 999px; font-size: 0.8rem; }
      .log-box { background: #0b1020; color: #e5e7eb; padding: 12px; border-radius: 10px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace; font-size: 0.9rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("🧩 PDP Crawler → Structured TXT + Images → ZIP")
st.caption("Paste any e‑commerce PDP URL, crawl visible text + images, organize data with AI, and download a ZIP.")

with st.expander("⚙️ Settings", expanded=False):
    model_name_input = st.text_input(
        "OpenAI text model (for structuring)",
        value="gpt-4o-mini"
    )
    st.markdown("⚠️ **Image Classification Note:** Image sorting requires a Vision model (like `gpt-4o`) which is automatically used internally, regardless of the text model chosen above. Ensure your API key supports it.")
    
    use_playwright_checkbox = st.checkbox(
        "Use Playwright fallback for 403/JS-heavy pages (requires install)",
        value=True
    )
    st.markdown(
        f"<span class='small-muted'>**OpenAI Status**: {'<span class="ok-badge">AVAILABLE</span>' if _OPENAI_AVAILABLE and os.getenv('OPENAI_API_KEY') else '<span class="warn-badge">UNAVAILABLE (Skipping AI)</span>'}. Requires OPENAI_API_KEY environment variable.</span>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f"<span class='small-muted'>**Playwright Status**: {'<span class="ok-badge">AVAILABLE</span>' if _PLAYWRIGHT_AVAILABLE else '<span class="warn-badge">UNAVAILABLE</span>'}. Run: <code>pip install playwright</code> then <code>playwright install chromium</code>.</span>",
        unsafe_allow_html=True,
    )

url = st.text_input(
    "Product URL (PDP)",
    placeholder="https://www.example.com/product/sku123"
)
start = st.button("🚀 Start Crawling", type="primary", use_container_width=True)

# Use st.empty to create containers for dynamic content
progress_placeholder = st.empty()
log_placeholder = st.empty()
text_preview_placeholder = st.empty()
zip_placeholder = st.empty()


def log_line(msg, level="info"):
    """Appends a new message to the log box."""
    # Get current log content or initialize
    if 'log_content' not in st.session_state:
        st.session_state.log_content = ""

    badge_html = {
        "info": "<span class='ok-badge'>INFO</span>",
        "warn": "<span class='warn-badge'>WARN</span>",
        "error": "<span class='err-badge'>ERROR</span>",
        "ok": "<span class='ok-badge'>SUCCESS</span>",
    }.get(level, "<span class='ok-badge'>INFO</span>")

    new_line = f"<div>{badge_html} {msg}</div>"
    st.session_state.log_content += new_line
    
    # Display the current log content
    log_placeholder.markdown(f"<div class='log-box'>{st.session_state.log_content}</div>", unsafe_allow_html=True)


if start:
    # Reset log for new run
    st.session_state.log_content = ""
    log_placeholder.markdown("<div class='log-box'></div>", unsafe_allow_html=True)

    if not url.strip():
        st.error("Please enter a valid PDP URL.")
        st.stop()

    # Initialize variables
    html = ""
    base_url = url
    visible_text = ""
    model_name = model_name_input
    use_playwright = use_playwright_checkbox
    job_slug = re.sub(r"[^A-Za-z0-9]+", "-", urlparse(url).netloc) or "job"
    
    progress = progress_placeholder.progress(0)


    try:
        # --- Stage 1: Fetch HTML ---
        progress.progress(5)
        log_line(f"Starting crawl for: **{url}**")
        
        try:
            resp = fetch_url(url)
            html = resp.text
            base_url = f"{resp.url}"
            log_line("Standard requests fetch complete.", level="info")
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", None)
            if status in (403, 406, 429) and use_playwright and _PLAYWRIGHT_AVAILABLE:
                log_line(f"HTTP Status {status} via requests. Trying Playwright headless browser…", level="warn")
                html, final_url = fetch_rendered_html(url)
                base_url = final_url
                log_line("Playwright fetch complete.", level="info")
            else:
                raise
        except Exception as e:
            # Fallback to Playwright for general errors if enabled
            if use_playwright and _PLAYWRIGHT_AVAILABLE:
                log_line(f"requests failed ({type(e).__name__}: {e}). Trying Playwright headless browser…", level="warn")
                html, final_url = fetch_rendered_html(url)
                base_url = final_url
                log_line("Playwright fetch complete.", level="info")
            else:
                raise

        # --- Stage 2: Extract visible text with fallbacks ---
        progress.progress(20)
        log_line("Extracting visible text (Content Filtering)…")
        visible_text = extract_visible_text(html)
        
        if len((visible_text or "").strip()) < 50:
            log_line(f"Extractor returned very little content ({len(visible_text)} chars); trying raw body text fallback.", level="warn")
            soup_raw = BeautifulSoup(html, "lxml")
            try:
                # Fallback to raw text of the body tag
                body = soup_raw.body
                body_text = body.get_text(" ", strip=True) if body else soup_raw.get_text(" ", strip=True)
            except Exception:
                body_text = soup_raw.get_text(" ", strip=True)
            visible_text = body_text

        # Final check: Add meta data if content is still almost empty
        if len((visible_text or "").strip()) < 10:
            log_line("Still almost empty. Adding <title>/OG meta hints.", level="warn")
            soup_meta = BeautifulSoup(html, "lxml")

            title_tag = soup_meta.title.string if soup_meta.title and soup_meta.title.string else ""
            og_title = soup_meta.find("meta", attrs={"property": "og:title"})
            og_desc = soup_meta.find("meta", attrs={"property": "og:description"}) or soup_meta.find("meta", attrs={"name": "description"})

            title_txt = title_tag.strip()
            ogt = og_title.get("content") if og_title else ""
            ogd = og_desc.get("content") if og_desc else ""

            # Join non-empty text pieces
            pieces = [t for t in [title_txt, ogt, ogd] if t]
            
            # Prepend/combine with existing visible_text if it exists
            final_text_pieces = [visible_text] if (visible_text or "").strip() else []
            final_text_pieces.extend(pieces)
            
            visible_text = "\n".join(final_text_pieces)


        log_line(f"Final extracted text length: {len(visible_text)} characters.", level="info")
        text_preview = visible_text[:600] + ("…" if len(visible_text) > 600 else "")
        with text_preview_placeholder.container():
             st.text_area("Preview of extracted text (read-only)", value=text_preview, height=200, disabled=True)


        # --- Stage 3: Extract Images ---
        progress.progress(35)
        log_line("Finding images on the page (img tags, srcset, meta, lazy-load attributes)…")
        images = extract_images(html, base_url)
        log_line(f"Found **{len(images)}** image candidates.", level="info")
        st.markdown(f"**Image Candidates Found**: {len(images)}", help="List of found image URLs.")


        # --- Stage 4: AI Structuring ---
        progress.progress(55)
        log_line(f"Structuring data with OpenAI using {model_name} (if configured)…")
        
        data_dict = None
        ai_note = None
        if _OPENAI_AVAILABLE and os.getenv("OPENAI_API_KEY"):
            data_dict, ai_note = run_openai_structuring(visible_text, base_url, model=model_name)

        if data_dict is None:
            # Fallback to basic structure if AI fails or is skipped
            data_dict = {
                "Brand_Name": "",
                "Product_title": "",
                "Brand_name_plus_product_name": "",
                "Price": "",
                "Product_description": visible_text[:800], # Use a snippet of the raw text
                "Technical_specifications": {},
                "Other": []
            }
            if ai_note:
                log_line(ai_note, level="warn")
            else:
                 log_line("AI structuring skipped (not configured). Using plain text fallback.", level="warn")
        else:
            log_line("AI structuring complete.", level="ok")

        structured_txt = render_structured_txt(data_dict)

        # --- Stage 5: Create ZIP with AI Classification ---
        progress.progress(75)
        log_line("Starting image download and AI classification (Requires Vision model like gpt-4o)...")
        
        # CRITICAL CHANGE: Pass log_line as a callback and use the updated function
        mem_zip, saved_count = create_zip_with_txt_and_images(
            structured_txt, 
            images, 
            base_url, 
            job_slug,
            st_log_callback=log_line # Pass the logging function
        )

        progress.progress(90)
        log_line(f"Successfully processed and sorted **{saved_count}** images and structured text. Ready for download.", level="ok")

        zip_name = f"pdp_package_{urlparse(base_url).netloc}.zip"
        # Use the dedicated placeholder for the download button
        with zip_placeholder.container():
            st.download_button(
                label="⬇️ Download ZIP (TXT + PDP_images)",
                data=mem_zip.getvalue(),
                file_name=zip_name,
                mime="application/zip",
                use_container_width=True,
            )

        progress.progress(100)
        log_line("All steps completed.", level="ok")

    except requests.HTTPError as e:
        progress.progress(0)
        st.error(f"HTTP Error: {e}")
        log_line(f"Fatal HTTP error: {e}", level="error")
    except RuntimeError as e:
        progress.progress(0)
        st.error(f"Configuration Error: {e}")
        log_line(f"Fatal Configuration error: {e}", level="error")
    except Exception as e:
        progress.progress(0)
        st.exception(f"Unexpected Error: {e}")
        log_line(f"Fatal error: {e}", level="error")

    # Ensure progress bar finishes even on error
    progress.progress(100)


# Footer note
st.markdown(
    """
    ---
    <span class='small-muted'>Tip: For JS-heavy sites, enable Playwright fallback (see Settings). Only crawl pages you are permitted to access under their ToS/robots.txt.</span>
    """,
    unsafe_allow_html=True,
)