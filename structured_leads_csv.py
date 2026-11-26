#!/usr/bin/env python3
"""structured_leads_csv.py — Shared structured daily CSV writer & Dhaka address parser.

Used across all lead-hunting pipelines (smart_hunt.py, maps_search.py, pharmacy hunts)
to ensure every saved lead has complete contact details, parsed physical address
components (house/plot, road, block, section/sector, area, postal code), and a
Google Maps location URL in `collected_leads/leads_YYYY-MM-DD.csv`.
"""

import csv
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import quote_plus

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_DIR = os.path.join(BASE_DIR, 'collected_leads')

STRUCTURED_COLUMNS = [
    'date',
    'platform',
    'business_name',
    'category',
    'qualification_score',
    'status',
    # Contact details
    'phone',
    'whatsapp',
    'email',
    'website',
    'has_website',
    'facebook_url',
    'page_url',
    # Structured physical location
    'house_plot',
    'road',
    'block',
    'section_sector',
    'area',
    'city',
    'postal_code',
    'full_address',
    'maps_url',
    # Traction & outreach tracking
    'rating_or_followers',
    'last_post_date',
    'open_state',
    'hours_text',
    'notes',
    'follow_up_date',
]

DHAKA_AREAS = [
    ('South Banasree', [r'\bsouth\s*banash?ree\b', r'\bdakhin\s*banash?ree\b']),
    ('Banasree', [r'\bbanash?ree\b']),
    ('Aftabnagar', [r'\baftab\s*n[ao]g[ao]r\b', r'\bjahurul\s*islam\s*city\b']),
    ('Meradia', [r'\bmeradia\b']),
    ('Rampura', [r'\brampura\b']),
    ('Merul Badda', [r'\bmerul\s*badda\b']),
    ('Badda', [r'\bbadda\b']),
    ('Khilgaon', [r'\bkhilgaon\b']),
    ('East Nakhalpara', [r'\beast\s*nakhalpara\b']),
    ('Nakhalpara', [r'\bnakhalpara\b']),
    ('Tejgaon', [r'\btejgaon\b']),
    ('Gulshan', [r'\bgulshan\b']),
    ('Banani', [r'\bbanani\b']),
    ('Baridhara', [r'\bbaridhara\b']),
    ('Bashundhara R/A', [r'\bbashundhara\b']),
    ('Uttara', [r'\buttara\b']),
    ('Nikunja', [r'\bnikunja\b']),
    ('Khilkhet', [r'\bkhilkhet\b']),
    ('Mohakhali', [r'\bmohakhali\b']),
    ('Mirpur', [r'\bmirpur\b']),
    ('Pallabi', [r'\bpallabi\b']),
    ('Mohammadpur', [r'\bmohammadpur\b']),
    ('Adabor', [r'\badabor\b']),
    ('Shyamoli', [r'\bshyamoli\b']),
    ('Dhanmondi', [r'\bdhanmondi\b']),
    ('Lalmatia', [r'\blalmatia\b']),
    ('Panthapath', [r'\bpanthapath\b']),
    ('Farmgate', [r'\bfarmgate\b']),
    ('Karwan Bazar', [r'\bkarwan\s*bazar\b']),
    ('Malibagh', [r'\bmalibagh\b']),
    ('Moghbazar', [r'\bmoghbazar\b']),
    ('Shantinagar', [r'\bshantinagar\b']),
    ('Kakrail', [r'\bkakrail\b']),
    ('Motijheel', [r'\bmotijheel\b']),
    ('Paltan', [r'\bpaltan\b']),
    ('Shahbagh', [r'\bshahbagh\b']),
    ('New Market', [r'\bnew\s*market\b']),
    ('Wari', [r'\bwari\b']),
    ('Lalbagh', [r'\blalbagh\b']),
    ('Jatrabari', [r'\bjatrabari\b']),
    ('Basabo', [r'\bbasabo\b']),
    ('Mugda', [r'\bmugda\b']),
    ('Demra', [r'\bdemra\b']),
    ('Savar', [r'\bsavar\b']),
    ('Keraniganj', [r'\bkeraniganj\b']),
]


def get_daily_csv_path(for_date=None):
    d = for_date or date.today().isoformat()
    os.makedirs(CSV_DIR, exist_ok=True)
    return os.path.join(CSV_DIR, f'leads_{d}.csv')


def normalize_bd_phone(phone):
    """Clean phone string and derive WhatsApp link if it is a BD mobile number."""
    if not phone:
        return '', ''
    raw = str(phone).strip()
    digits = re.sub(r'\D', '', raw)
    wa = ''
    if digits.startswith('8801') and len(digits) == 13:
        wa = f'https://wa.me/{digits}'
    elif digits.startswith('01') and len(digits) == 11:
        wa = f'https://wa.me/88{digits}'
    return raw, wa


def parse_dhaka_address(address, fallback_text=''):
    """Parse unstructured Dhaka address into house_plot, road, block, section_sector, area, city, postal_code."""
    addr = (address or '').strip()
    combined = f'{addr} {fallback_text or ""}'.strip()

    # 1. Postal code (Dhaka 1000-1399)
    postal_code = ''
    pm = re.search(r'(?:dhaka[\s\-,]*|,\s*|\s)(1[0-3]\d{2})\b', addr, re.IGNORECASE)
    if pm:
        postal_code = pm.group(1)

    # 2. Block
    block = ''
    bm = re.search(r'\bblock[\s:\-#]*([A-Z]{1,2}\d?|\d+)\b', addr, re.IGNORECASE)
    if bm:
        block = f'Block {bm.group(1).upper()}'
    elif re.search(r'\b([A-GI-M])-\d{1,3}\b', addr):
        # e.g. "B-52, Eastern Housing Project" (exclude H- which means House)
        hm_b = re.search(r'\b([A-GI-M])-\d{1,3}\b', addr)
        if hm_b and 'banasree' in combined.lower():
            block = f'Block {hm_b.group(1).upper()}'

    # 3. Section / Sector
    section_sector = ''
    sm = re.search(r'\b(sector|section|sec\.?)[\s:\-#]*([0-9]+[A-Z]?)\b', addr, re.IGNORECASE)
    if sm:
        label = 'Section' if sm.group(1).lower().startswith('sectio') else 'Sector'
        section_sector = f'{label} {sm.group(2).lstrip("0") or sm.group(2)}'

    # 4. Road / Avenue
    road_parts = []
    # Numbered Road / Rd / R-
    for rm in re.finditer(r'\b(?:road|rd\.?)[\s:\-#]*(?:no\.?)?[\s:\-#]*(\d+[A-Za-z]?)\b', addr, re.IGNORECASE):
        val = f'Road {rm.group(1)}'
        if val not in road_parts:
            road_parts.append(val)
    if not road_parts:
        rm_short = re.search(r'\bR-(\d+[A-Za-z]?)\b', addr)
        if rm_short:
            road_parts.append(f'Road {rm_short.group(1)}')

    # Avenue
    am = re.search(r'\b(?:ave(?:nue)?\.?)[\s:\-#]*(?:no\.?)?[\s:\-#]*(\d+[A-Za-z]?)\b', addr, re.IGNORECASE)
    if am:
        road_parts.append(f'Avenue {am.group(1)}')

    # Named roads
    named_patterns = [
        (r'dakhin\s+banash?ree\s+project\s+r(?:oa)?d', 'Dakhin Banasree Project Road'),
        (r'jahurul\s+islam\s+ave(?:nue)?', 'Jahurul Islam Avenue'),
        (r'80\s*(?:feet|ft)\s*ns\s*r(?:oa)?d', '80ft NS Road'),
        (r'banash?ree\s+main\s+r(?:oa)?d', 'Banasree Main Road'),
        (r'aftab\s*n[ao]g[ao]r\s+main\s+r(?:oa)?d', 'Aftabnagar Main Road'),
        (r'meradia\s+r(?:oa)?d', 'Meradia Road'),
        (r'dit\s+r(?:oa)?d', 'DIT Road'),
        (r'pragati\s+sarani', 'Pragati Sarani'),
        (r'\bmain\s+r(?:oa)?d\b', 'Main Road'),
    ]
    for pat, label in named_patterns:
        if re.search(pat, addr, re.IGNORECASE):
            # Avoid adding generic "Main Road" if specific Main Road already added
            if label == 'Main Road' and any('Main Road' in p for p in road_parts):
                continue
            if label not in road_parts:
                road_parts.append(label)

    road = ', '.join(road_parts)

    # 5. House / Plot / Holding
    house_parts = []
    hm = re.search(r'\b(?:house|holding)[\s:\-#]*(?:no\.?)?[\s:\-#]*([0-9]+(?:\s*[&/\-]\s*[0-9]+)?[A-Za-z]?)\b', addr, re.IGNORECASE)
    if hm:
        house_parts.append(f'House {re.sub(r"\s+", " ", hm.group(1)).strip()}')
    else:
        hm_short = re.search(r'\bH-(\d+[A-Za-z]?)\b', addr)
        if hm_short:
            house_parts.append(f'House {hm_short.group(1)}')

    plm = re.search(r'\b(?:plot|plat)[\s:\-#]*(?:no\.?)?[\s:\-#]*([0-9]+(?:\([A-Za-z\-]+\)|[A-Za-z/\-&0-9]*)?)', addr, re.IGNORECASE)
    if plm:
        house_parts.append(f'Plot {plm.group(1)}')

    if not house_parts:
        # Leading address number like "360/1," or "12/13," or "B-52,"
        lead_m = re.match(r'^\s*([A-Z]-\d+|\d+/\d+)\b', addr)
        if lead_m:
            house_parts.append(lead_m.group(1))

    house_plot = ', '.join(house_parts)

    # 6. Area (match in raw address first, then fallback_text)
    areas_found = []
    for canonical, pats in DHAKA_AREAS:
        if any(re.search(p, addr, re.IGNORECASE) for p in pats):
            if canonical == 'Banasree' and 'South Banasree' in areas_found:
                continue
            if canonical == 'Nakhalpara' and 'East Nakhalpara' in areas_found:
                continue
            if canonical == 'Badda' and 'Merul Badda' in areas_found:
                continue
            areas_found.append(canonical)
    if not areas_found and fallback_text:
        for canonical, pats in DHAKA_AREAS:
            if any(re.search(p, fallback_text, re.IGNORECASE) for p in pats):
                if canonical == 'Banasree' and 'South Banasree' in areas_found:
                    continue
                areas_found.append(canonical)
    area = ', '.join(areas_found[:2])

    # 7. City
    city = 'Dhaka' if ('dhaka' in combined.lower() or postal_code or area) else ''

    return {
        'house_plot': house_plot,
        'road': road,
        'block': block,
        'section_sector': section_sector,
        'area': area,
        'city': city,
        'postal_code': postal_code,
        'full_address': addr,
    }


def build_maps_url(business_name='', address='', cid='', place_id='', existing_maps_url=''):
    """Return the most accurate Google Maps URL available for the lead."""
    if existing_maps_url and 'google.com/maps' in existing_maps_url or (existing_maps_url and 'maps.google.com' in existing_maps_url):
        return existing_maps_url
    if cid:
        return f'https://maps.google.com/?cid={cid}'
    if place_id:
        return f'https://www.google.com/maps/place/?q=place_id:{place_id}'
    query = ' '.join(p for p in [business_name, address] if p).strip()
    if query:
        return f'https://www.google.com/maps/search/?api=1&query={quote_plus(query)}'
    return ''


def build_structured_row(lead_dict, cid='', place_id='', maps_url='', area_hint=''):
    """Normalize any pipeline lead dict into the full STRUCTURED_COLUMNS row."""
    business_name = (lead_dict.get('business_name') or lead_dict.get('name') or '').strip()
    address = (lead_dict.get('full_address') or lead_dict.get('address') or '').strip()
    page_url = (lead_dict.get('page_url') or '').strip()
    website = (lead_dict.get('website') or '').strip()

    # Separate facebook_url from standalone website
    fb_url = (lead_dict.get('facebook_url') or '').strip()
    if not fb_url:
        if 'facebook.com' in page_url.lower():
            fb_url = page_url
        elif 'facebook.com' in website.lower():
            fb_url = website

    real_website = '' if ('facebook.com' in website.lower() or 'instagram.com' in website.lower()) else website
    has_website = 'true' if real_website else 'false'

    phone_raw, wa_url = normalize_bd_phone(lead_dict.get('phone', ''))
    whatsapp = (lead_dict.get('whatsapp') or wa_url).strip()

    fallback_ctx = ' '.join(filter(None, [business_name, area_hint, lead_dict.get('notes', '')]))
    loc = parse_dhaka_address(address, fallback_text=fallback_ctx)

    resolved_maps_url = build_maps_url(
        business_name=business_name,
        address=address or loc['area'],
        cid=cid or lead_dict.get('cid', ''),
        place_id=place_id or lead_dict.get('place_id', ''),
        existing_maps_url=maps_url or lead_dict.get('maps_url', '') or (page_url if 'maps.google' in page_url or 'google.com/maps' in page_url else ''),
    )

    rating_or_followers = (
        lead_dict.get('rating_or_followers')
        or lead_dict.get('followers')
        or (f"{lead_dict.get('rating')}★ ({lead_dict.get('reviews')} reviews)" if lead_dict.get('reviews') else '')
    )

    fud = lead_dict.get('follow_up_date') or (date.today() + timedelta(days=3)).isoformat()

    return {
        'date': lead_dict.get('date') or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'platform': lead_dict.get('platform') or lead_dict.get('source') or 'unknown',
        'business_name': business_name,
        'category': lead_dict.get('category', ''),
        'qualification_score': str(lead_dict.get('qualification_score', '')),
        'status': lead_dict.get('status') or 'new',
        'phone': phone_raw,
        'whatsapp': whatsapp,
        'email': (lead_dict.get('email') or '').strip(),
        'website': real_website,
        'has_website': has_website,
        'facebook_url': fb_url,
        'page_url': page_url or fb_url or resolved_maps_url,
        'house_plot': lead_dict.get('house_plot') or loc['house_plot'],
        'road': lead_dict.get('road') or loc['road'],
        'block': lead_dict.get('block') or loc['block'],
        'section_sector': lead_dict.get('section_sector') or loc['section_sector'],
        'area': lead_dict.get('area') or loc['area'],
        'city': lead_dict.get('city') or loc['city'],
        'postal_code': lead_dict.get('postal_code') or loc['postal_code'],
        'full_address': loc['full_address'],
        'maps_url': resolved_maps_url,
        'rating_or_followers': rating_or_followers,
        'last_post_date': lead_dict.get('last_post_date', ''),
        'open_state': lead_dict.get('open_state', ''),
        'hours_text': lead_dict.get('hours_text', ''),
        'notes': lead_dict.get('notes', ''),
        'follow_up_date': fud,
    }


def ensure_daily_csv(csv_path=None):
    path = csv_path or get_daily_csv_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        with open(path, 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=STRUCTURED_COLUMNS)
            writer.writeheader()
    return path


def append_structured_lead(lead_dict, csv_path=None, cid='', place_id='', maps_url='', area_hint=''):
    """Append a structured lead row to today's daily CSV."""
    path = ensure_daily_csv(csv_path)
    row = build_structured_row(lead_dict, cid=cid, place_id=place_id, maps_url=maps_url, area_hint=area_hint)

    with open(path, 'a', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=STRUCTURED_COLUMNS)
        writer.writerow(row)
    return 'saved', path
