#!/usr/bin/env python3
"""
Gmail Email Triage System

Automatically classifies and archives Gmail inbox emails into:
- ACTION: Needs Nico's reply/attention
- READ:   Read-once then archive — summarize in digest, archive immediately (building notices, school updates, investor letters, group list threads)
- KEEP: Important but no reply needed (leave in inbox)
- ARCHIVE: Noise (newsletters, marketing, notifications)

Usage:
  python3 triage.py                     # Process today's emails
  python3 triage.py --dry-run --days 5  # Preview last 5 days without archiving
  python3 triage.py --no-archive        # Generate digest without moving emails
  python3 triage.py --hours 4           # Process last 4 hours only
"""

import json
import os
import re
import time
import base64
import argparse
import sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Optional
from email.utils import parsedate_to_datetime

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError as CalendarHttpError
from googleapiclient.errors import HttpError

import anthropic
import urllib.request

# Configuration
_HOME = os.path.expanduser('~')
TOKEN_PATH = os.path.join(_HOME, '.config/gmail-brain/token.json')
STATE_PATH = os.path.join(_HOME, '.config/gmail-brain/triage_state.json')
CRM_PATH = '/Users/nicolas/.openclaw/workspace/crm/contacts.json'
DIGEST_DIR = '/Users/nicolas/.openclaw/workspace/crm'
SILENT_ARCHIVE_PATH = os.path.join(os.path.dirname(__file__), '..', 'silent_archive.txt')

# Rate limiting
GMAIL_DELAY = 0.05  # 20 req/sec
API_BACKOFF = [1, 2, 4, 8, 16]


def extract_sender_name(from_field: str) -> str:
    """Extract clean display name from 'Name <email@domain.com>' format."""
    from_field = from_field.strip()
    # Try to get display name before <
    match = re.match(r'^"?([^"<]+)"?\s*<', from_field)
    if match:
        name = match.group(1).strip().strip('"').strip("'")
        if name:
            return name
    # Fall back to local part of email
    email_match = re.search(r'([\w\.\-\+]+)@', from_field)
    if email_match:
        return email_match.group(1)
    return from_field


class EmailTriager:
    def __init__(self, dry_run: bool = False, no_archive: bool = False, all_inbox: bool = False):
        self.dry_run = dry_run
        self.no_archive = no_archive
        self.all_inbox = all_inbox
        self.gmail_service = None
        self.anthropic_client = None
        self.crm_emails = set()
        self.processed_ids = set()
        self.state = self.load_state()
        self.shopping_list = []
        self.shopping_list_path = '/Users/nicolas/brain/andre/site-internal/src/app/shopping/data.json'
        self.shopping_list_updated = False
        self.silent_entries = self.load_silent_archive()

        self.load_crm_contacts()
        self.load_shopping_list()
        self.setup_gmail()
        self.setup_anthropic()

    def load_silent_archive(self) -> list:
        """Load silent archive list."""
        if not os.path.exists(SILENT_ARCHIVE_PATH):
            return []
        with open(SILENT_ARCHIVE_PATH) as f:
            return [line.strip().lower() for line in f if line.strip() and not line.startswith('#')]

    def load_state(self) -> dict:
        """Load processing state to avoid reprocessing emails"""
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH) as f:
                return json.load(f)
        return {'processed_ids': [], 'last_run': None}

    def save_state(self):
        """Save current processing state"""
        self.state['processed_ids'] = list(self.processed_ids)
        self.state['last_run'] = datetime.now().isoformat()

        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, 'w') as f:
            json.dump(self.state, f, indent=2)

    def load_crm_contacts(self):
        """Load email addresses from CRM contacts"""
        try:
            with open(CRM_PATH) as f:
                contacts = json.load(f)
            self.crm_emails = {contact['email'].lower() for contact in contacts if contact.get('email')}
            print(f"Loaded {len(self.crm_emails)} CRM contacts")
        except FileNotFoundError:
            print(f"Warning: CRM contacts not found at {CRM_PATH}")
            self.crm_emails = set()

    def load_shopping_list(self):
        """Load shopping list for purchase detection"""
        try:
            with open(self.shopping_list_path) as f:
                self.shopping_list = json.load(f)
            print(f"Loaded {len(self.shopping_list)} shopping list items")
        except FileNotFoundError:
            print(f"Warning: Shopping list not found at {self.shopping_list_path}")
            self.shopping_list = []
        except json.JSONDecodeError as e:
            print(f"Warning: Error parsing shopping list: {e}")
            self.shopping_list = []

    def save_shopping_list(self):
        """Save updated shopping list back to disk"""
        if not self.shopping_list_updated or self.dry_run:
            return

        try:
            os.makedirs(os.path.dirname(self.shopping_list_path), exist_ok=True)
            with open(self.shopping_list_path, 'w') as f:
                json.dump(self.shopping_list, f, indent=2)
            print(f"Updated shopping list saved to {self.shopping_list_path}")
        except Exception as e:
            print(f"Error saving shopping list: {e}")

    def setup_gmail(self):
        """Setup Gmail API client"""
        with open(TOKEN_PATH) as f:
            data = json.load(f)

        creds = Credentials(
            token=data['token'],
            refresh_token=data['refresh_token'],
            token_uri=data['token_uri'],
            client_id=data['client_id'],
            client_secret=data['client_secret'],
            scopes=data['scopes']
        )

        if creds.expired:
            creds.refresh(Request())
            data['token'] = creds.token
            with open(TOKEN_PATH, 'w') as f:
                json.dump(data, f, indent=2)

        self.gmail_service = build('gmail', 'v1', credentials=creds)
        self.calendar_service = build('calendar', 'v3', credentials=creds)
        self.calendar_id = 'nicolas.grasset@gmail.com'

    def setup_anthropic(self):
        """Setup AI client — uses OpenRouter (gemini-flash) for classification."""
        self.openrouter_key = None

        try:
            with open(os.path.join(_HOME, '.openclaw/secrets.json')) as f:
                secrets = json.load(f)
            self.openrouter_key = (
                secrets.get('env', {}).get('OPENROUTER_API_KEY') or
                secrets.get('openrouter_api_key') or
                os.getenv('OPENROUTER_API_KEY')
            )
        except FileNotFoundError:
            self.openrouter_key = os.getenv('OPENROUTER_API_KEY')

        # Keep anthropic client as fallback (not used currently)
        self.anthropic_client = None

        if not self.openrouter_key:
            print("Warning: No OpenRouter API key found, using heuristics only")

    def gmail_api_call(self, func):
        """Make Gmail API call with backoff"""
        for delay in API_BACKOFF + [None]:
            try:
                result = func()
                time.sleep(GMAIL_DELAY)
                return result
            except HttpError as e:
                if delay is None or e.resp.status not in (429, 500, 503):
                    raise
                print(f"  [{e.resp.status}] backing off {delay}s...")
                time.sleep(delay)

    def get_inbox_emails(self, days: int = 1, date: Optional[str] = None,
                         hours: Optional[int] = None) -> List[str]:
        """Get inbox email IDs from specified time period"""
        if hours is not None:
            end_date = datetime.now()
            start_date = end_date - timedelta(hours=hours)
        elif date:
            target_date = datetime.strptime(date, '%Y-%m-%d')
            start_date = target_date
            end_date = target_date + timedelta(days=1)
        else:
            end_date = datetime.now()
            start_date = end_date - timedelta(days=days)

        after = start_date.strftime('%Y/%m/%d')
        before = (end_date + timedelta(days=1)).strftime('%Y/%m/%d')
        query = f'in:inbox after:{after} before:{before}'

        print(f"Fetching emails from {start_date.strftime('%Y-%m-%d %H:%M')} to {end_date.strftime('%Y-%m-%d %H:%M')}...")

        message_ids = []
        page_token = None

        while True:
            result = self.gmail_api_call(lambda: 
                self.gmail_service.users().messages().list(
                    userId='me',
                    q=query,
                    pageToken=page_token,
                    maxResults=500
                ).execute()
            )

            messages = result.get('messages', [])
            message_ids.extend([msg['id'] for msg in messages])

            page_token = result.get('nextPageToken')
            if not page_token:
                break

        print(f"Found {len(message_ids)} emails in inbox")
        return message_ids

    def get_email_details(self, msg_id: str) -> Optional[dict]:
        """Get email details from Gmail API"""
        try:
            message = self.gmail_api_call(lambda:
                self.gmail_service.users().messages().get(
                    userId='me',
                    id=msg_id,
                    format='full'
                ).execute()
            )
            return self.parse_email(message)
        except Exception as e:
            print(f"Error fetching email {msg_id}: {e}")
            return None

    def parse_email(self, message: dict) -> dict:
        """Parse Gmail API message into structured format"""
        headers = {h['name'].lower(): h['value'] for h in message['payload'].get('headers', [])}

        body = self.extract_body(message['payload'])

        # Parse received date
        date_str = headers.get('date', '')
        try:
            received_at = parsedate_to_datetime(date_str).astimezone(timezone.utc)
        except Exception:
            received_at = None

        ics_data = self.extract_ics(message['payload'])

        return {
            'id': message['id'],
            'thread_id': message['threadId'],
            'subject': headers.get('subject', '(no subject)'),
            'from': headers.get('from', ''),
            'to': headers.get('to', ''),
            'cc': headers.get('cc', ''),
            'bcc': headers.get('bcc', ''),
            'date': date_str,
            'received_at': received_at,
            'list_unsubscribe': headers.get('list-unsubscribe'),
            'body': body[:1500],
            'labels': message.get('labelIds', []),
            'ics': ics_data,  # Raw ICS string if found, else None
        }

    def extract_ics(self, payload: dict) -> Optional[str]:
        """Extract ICS/calendar attachment from email payload."""
        mime = payload.get('mimeType', '')
        if 'calendar' in mime or mime == 'text/calendar':
            data = payload.get('body', {}).get('data', '')
            if data:
                return base64.urlsafe_b64decode(data).decode('utf-8', errors='replace')
        for part in payload.get('parts', []):
            result = self.extract_ics(part)
            if result:
                return result
        return None

    def parse_ics(self, ics_text: str) -> Optional[dict]:
        """Parse an ICS string into a simple dict with event details."""
        try:
            import re as _re
            def get_val(key):
                # Handles both DTSTART and DTSTART;TZID=... variants
                m = _re.search(rf'^{key}[;:][^\r\n]+', ics_text, _re.MULTILINE)
                if not m: return None
                return m.group(0).split(':', 1)[-1].strip()

            def parse_dt(val):
                if not val: return None
                # Strip TZID param if present (already split on ':')
                val = val.split(';')[-1] if ';' in val else val
                # Try various formats
                for fmt in ('%Y%m%dT%H%M%SZ', '%Y%m%dT%H%M%S', '%Y%m%d'):
                    try:
                        return datetime.strptime(val[:len(fmt.replace('%','XX').replace('X',''))], fmt)
                    except:
                        pass
                return None

            summary = get_val('SUMMARY')
            location = get_val('LOCATION')
            description = get_val('DESCRIPTION')
            dtstart_raw = get_val('DTSTART')
            dtend_raw = get_val('DTEND')
            organizer = get_val('ORGANIZER')
            method = get_val('METHOD')  # REQUEST, CANCEL, etc.

            dtstart = parse_dt(dtstart_raw)
            dtend = parse_dt(dtend_raw)

            if not summary or not dtstart:
                return None

            return {
                'summary': summary,
                'location': location or '',
                'description': (description or '').replace('\\n', '\n').replace('\\,', ','),
                'dtstart': dtstart,
                'dtend': dtend,
                'organizer': organizer or '',
                'method': method or 'REQUEST',
            }
        except Exception as e:
            print(f"ICS parse error: {e}")
            return None

    def create_calendar_event_from_ics(self, ics_event: dict, email: dict) -> Optional[str]:
        """Create a Google Calendar event from parsed ICS data. Returns event ID or None."""
        if self.dry_run or self.no_archive:
            print(f"  [dry-run] Would create calendar event: {ics_event['summary']}")
            return None

        try:
            start = ics_event['dtstart']
            end = ics_event['dtend'] or (start + timedelta(hours=1))

            # Check if all-day or timed
            if start.hour == 0 and start.minute == 0 and (ics_event['dtstart'] and len(str(ics_event['dtstart'])) <= 10):
                start_field = {'date': start.strftime('%Y-%m-%d')}
                end_field = {'date': end.strftime('%Y-%m-%d')}
            else:
                start_field = {'dateTime': start.strftime('%Y-%m-%dT%H:%M:%S'), 'timeZone': 'America/New_York'}
                end_field = {'dateTime': end.strftime('%Y-%m-%dT%H:%M:%S'), 'timeZone': 'America/New_York'}

            body = {
                'summary': ics_event['summary'],
                'location': ics_event['location'],
                'description': ics_event['description'] or f"Calendar invite from {email['from']}",
                'start': start_field,
                'end': end_field,
            }

            result = self.calendar_service.events().insert(
                calendarId=self.calendar_id, body=body
            ).execute()
            event_id = result.get('id')
            print(f"  Created calendar event: {ics_event['summary']} ({start}) id={event_id}")
            return event_id
        except Exception as e:
            print(f"  Calendar event creation failed: {e}")
            return None

    def extract_body(self, payload: dict) -> str:
        """Extract text body from email payload"""
        mime_type = payload.get('mimeType', '')

        if mime_type == 'text/plain':
            data = payload.get('body', {}).get('data', '')
            if data:
                return base64.urlsafe_b64decode(data).decode('utf-8', errors='replace')

        elif mime_type == 'text/html':
            data = payload.get('body', {}).get('data', '')
            if data:
                html = base64.urlsafe_b64decode(data).decode('utf-8', errors='replace')
                text = re.sub(r'<[^>]+>', ' ', html)
                return re.sub(r'\s+', ' ', text).strip()

        for part in payload.get('parts', []):
            result = self.extract_body(part)
            if result and result.strip():
                return result

        return ''

    def classify_email_heuristic(self, email: dict) -> Tuple[str, str]:
        """Apply heuristic classification rules"""
        from_addr = email['from'].lower()
        subject = email['subject'].lower()
        body = email['body'].lower()

        from_email_match = re.search(r'[\w\.\-\+]+@[\w\.-]+\.\w+', from_addr)
        from_email = from_email_match.group(0) if from_email_match else from_addr

        # --- Silent archive check (highest priority) ---
        for entry in self.silent_entries:
            if entry in from_addr:
                return 'ARCHIVE', f'Silent archive: {entry}'

        # --- Auto-ARCHIVE: only the clearest junk, everything else goes to AI ---
        # Pure spam/system senders (no useful content ever)
        if any(pattern in from_email for pattern in [
            'bounce@', 'postmaster@', 'mailer-daemon@',
            'googlealerts-noreply@google.com',
            'usps@informeddelivery', 'informed.delivery@'
        ]):
            return 'ARCHIVE', 'Automated system message'

        # LinkedIn: job alerts and newsletters (not personal InMail)
        if 'linkedin.com' in from_email:
            if any(p in subject for p in ['job alert', 'people also viewed', 'weekly jobs', 'new jobs', 'your job alert']):
                return 'ARCHIVE', 'LinkedIn job alert'
            if 'newsletters-noreply@linkedin.com' in from_email:
                return 'ARCHIVE', 'LinkedIn newsletter'

        if 'github.com' in from_email and any(p in subject for p in [
            'dependabot', 'security alert', 'workflow run', 'action run'
        ]):
            return 'ARCHIVE', 'GitHub automated notification'

        # Political fundraising (high volume, low signal)
        if any(p in from_addr for p in [
            'equalitypac', 'actblue', 'dccc.org', 'dnc.org', 'rnc.org',
            'state-elections.org'
        ]):
            return 'ARCHIVE', 'Political fundraising email'

        # NOTE: Removed catch-all unsubscribe/noreply rules — let AI decide on those.
        # Many useful emails (concert tickets, service announcements, investor alerts)
        # have unsubscribe links. AI will classify them as READ or KEEP as appropriate.

        # --- READ: known read-once sources — summarize + archive immediately ---
        # Building / home (EastonConcierge delivery notices are handled as purchases above)
        if any(p in from_addr for p in ['rentcafe.com', 'eastonconcierg', 'theeaston']):
            if 'delivery' not in subject and 'package' not in subject:
                return 'READ', 'Building notice — The Easton'

        # Daycare: routine ops → ARCHIVE, substantive updates → READ
        if 'mybrighthorizons.com' in from_email or 'brighthorizons.com' in from_email:
            subj_l = email['subject'].lower()
            if any(p in subj_l for p in ['check-in', 'check-out', 'daily report', 'daily message', 'morning message', 'menu for']):
                return 'ARCHIVE', 'BH92 routine daily update'
            return 'READ', 'BH92 school communication — summarize and archive'

        # PEF Deal Flow — always READ (deal flow list, summarize + archive)
        if '[pef deal flow]' in subject or '[pef]' in subject or 'pef deal flow' in body[:200]:
            return 'READ', 'PEF Deal Flow — summarize and archive'

        # Investor letters / fund reporting
        if any(p in from_addr for p in ['aduroadvisors.com', 'eniac', 'fundpanel']):
            return 'READ', 'Investor/fund communication — summarize and archive'

        # LHV / Lerer Hippeau Founders list
        if 'lererhippeau.com' in from_email or 'lhvfounders' in from_email:
            return 'READ', 'LHV Founders group thread — summarize and archive'

        # --- Maggie Mullane: never auto-archive, always goes to AI ---
        if 'mamullane@gmail.com' in from_email:
            return 'UNCLEAR', 'Maggie Mullane (BH92 parent) — check if reply needed'

        # --- Known contact: flag for AI but hint toward ACTION ---
        # Don't auto-classify — CRM contacts can send announcements (READ) or newsletters (ARCHIVE) too.
        if from_email in self.crm_emails:
            return 'UNCLEAR', 'Known contact — check if this needs a reply or is just informational'

        # --- Fall through to AI ---
        return 'UNCLEAR', 'Needs AI classification'

    def detect_purchase(self, email: dict) -> Tuple[bool, str, List[str]]:
        """Detect if email is a purchase confirmation and return matching shopping items"""
        from_addr = email['from'].lower()
        subject = email['subject'].lower()
        body = email['body'].lower()

        purchase_patterns = [
            'order confirmed', 'order confirmation', 'your order',
            'thank you for your purchase', 'shipping confirmation',
            'has shipped', 'out for delivery', 'delivered', 'has been delivered',
            'your order has shipped', 'order shipped', 'shipment notification',
            'order #', 'order number', 'confirmation number'
        ]

        retailer_domains = [
            'amazon.com', 'grove.co', 'bookshop.org',
            'ship-confirm@amazon.com', 'auto-confirm@amazon.com'
        ]

        is_purchase = False
        purchase_type = ""

        for domain in retailer_domains:
            if domain in from_addr:
                is_purchase = True
                break

        if '#' in subject and any(p in subject for p in ['order', 'confirmation', 'thank you']):
            is_purchase = True

        for pattern in purchase_patterns:
            if pattern in subject or pattern in body:
                is_purchase = True
                if 'shipped' in pattern or 'delivery' in pattern:
                    purchase_type = "shipped"
                elif 'delivered' in pattern:
                    purchase_type = "delivered"
                elif 'confirmed' in pattern or 'confirmation' in pattern or 'purchase' in pattern:
                    purchase_type = "ordered"
                break

        if not is_purchase:
            return False, "", []

        if not purchase_type:
            purchase_type = "ordered"

        matched_items = self.match_shopping_items(email, subject, body)
        return True, purchase_type, matched_items

    def match_shopping_items(self, email: dict, subject: str, body: str) -> List[str]:
        """Match email content against shopping list items"""
        if not self.shopping_list:
            return []

        matched_item_ids = []
        search_text = f"{subject} {body}".lower()

        for item in self.shopping_list:
            item_keywords = []
            name_parts = item['name'].lower().split()
            item_keywords.extend(name_parts)

            if item.get('description'):
                desc_words = item['description'].lower().split()[:10]
                item_keywords.extend(desc_words)

            common_words = {'the', 'a', 'an', 'and', 'or', 'but', 'for', 'with', 'to', 'from', 'of', 'in', 'on', 'at'}
            item_keywords = [w for w in item_keywords if len(w) > 2 and w not in common_words]

            matches = 0
            distinctive_keywords = []

            for keyword in item_keywords:
                if keyword in search_text:
                    matches += 1
                    if any(char.isdigit() for char in keyword) or len(keyword) > 6:
                        distinctive_keywords.append(keyword)

            if matches >= 2 or len(distinctive_keywords) >= 1:
                matched_item_ids.append(item['id'])
                print(f"  Matched shopping item '{item['name']}' (ID: {item['id']})")

        return matched_item_ids

    def update_shopping_items(self, item_ids: List[str], new_status: str):
        """Update status of matched shopping list items"""
        if not item_ids or self.dry_run:
            return

        updated_count = 0
        for item in self.shopping_list:
            if item['id'] in item_ids:
                old_status = item['status']
                status_order = ['pending', 'ordered', 'delivered']
                old_index = status_order.index(old_status) if old_status in status_order else 0
                new_index = status_order.index(new_status) if new_status in status_order else 0

                if new_index > old_index:
                    item['status'] = new_status
                    updated_count += 1
                    self.shopping_list_updated = True
                    print(f"  Updated item '{item['name']}' status: {old_status} → {new_status}")

        if updated_count > 0:
            print(f"Updated {updated_count} shopping list items")

        return updated_count

    def classify_email_ai(self, email: dict, hint: str = '') -> Tuple[str, str]:
        """Use gemini-2.5-flash via OpenRouter to classify ambiguous emails."""
        if not self.openrouter_key:
            return 'KEEP', 'No AI available, keeping safe'

        hint_line = f"\nNote: {hint}" if hint else ''
        prompt = f"""You are classifying an email for Nico Grasset (personal Gmail, not work).{hint_line}

Classify as one of:
- ACTION: Email needs a reply. This includes:
  * Any personal email from someone Nico knows (friend, family, recruiter, service provider asking something)
  * Any email with a direct question or request directed at Nico personally
  * Recruiter emails: ACTION if the role/offer seems real and specific (Nico replies to be polite even when bad timing)
  * Any new person reaching out directly (not via a mailing list)
- READ: Worth reading once but no reply needed, and doesn't need to stay in inbox. Archive after summarizing. Examples:
  * Building/apartment notices (maintenance, policy changes, events)
  * School or daycare updates with substantive info (policy changes, curriculum updates, event planning)
  * Fund/investor letters, quarterly reports, financial disclosures
  * Group list threads with interesting content (founder communities, professional lists)
  * Service announcements from things Nico actively uses that have real info (not just marketing)
  * Ticket/event announcements for artists/events Nico follows (concerts, shows, etc.)
- KEEP: ONLY use for emails that need to stay visible in inbox because Nico hasn't acted yet. Examples:
  * An upcoming event or meeting he needs to remember (within the next 2 weeks)
  * A bill/invoice that is actually DUE and unpaid (not just a statement)
  * A time-sensitive alert requiring action TODAY
  * Do NOT use KEEP for receipts, confirmations, or statements — those are READ
- ARCHIVE: Silent archive — no summary shown. Use this ONLY when there is genuinely nothing useful to know. Examples:
  * Pure marketing/promotional emails with no content value (sales, discounts, "we miss you")
  * Newsletters where the subject alone makes clear it's not worth a summary
  * Automated transactional noise Nico definitely doesn't care about (LinkedIn "X viewed your profile", GitHub CI runs, USPS digest)
  * Political fundraising blasts

Rules:
- When in doubt between ACTION and READ: choose ACTION
- When in doubt between READ and KEEP: ALWAYS choose READ. KEEP should be rare — maybe 3-5 emails total in a normal inbox sweep. If it's a receipt, statement, confirmation, or notification: READ, not KEEP.
- When in doubt between READ and ARCHIVE: ALWAYS choose READ — Nico prefers to see too much. Only choose ARCHIVE if you are confident there is zero information value.
- NEVER classify as ARCHIVE if a real human wrote this email personally to Nico
- For recruiters: ACTION unless it's clearly a mass-blast template with zero role detail
- Concert/event tickets, building notices, school updates, investor comms, service announcements = READ
- Anything with a date, location, dollar amount, or deadline = READ at minimum

Email from: {email['from']}
Subject: {email['subject']}
Body preview: {email['body'][:800]}

Respond with exactly one line: CLASSIFICATION|reason
Example: ACTION|Recruiter at Series B fintech with specific Staff PM role — worth a polite reply
Example: READ|Concert announcement for artist Nico follows — has venue/date info worth noting"""

        try:
            import urllib.request as _urllib
            req_body = json.dumps({
                "model": "google/gemini-2.5-flash",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 120
            }).encode()
            req = _urllib.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=req_body,
                headers={
                    "Authorization": f"Bearer {self.openrouter_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://grasset.me",
                    "X-Title": "email-triage"
                },
                method="POST"
            )
            with _urllib.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
            result = data['choices'][0]['message']['content'].strip()
            if '|' in result:
                classification, summary = result.split('|', 1)
                classification = classification.strip().upper()
                if classification in ('ACTION', 'READ', 'KEEP', 'ARCHIVE'):
                    return classification, summary.strip()

        except Exception as e:
            print(f"AI classification error: {e}")

        return 'KEEP', 'AI classification failed, keeping safe'

    def summarize_for_read(self, email: dict, reason: str) -> str:
        """Generate a 1-3 sentence summary for READ emails using AI."""
        if not self.openrouter_key:
            return reason  # Fall back to classification reason

        prompt = f"""Summarize this email in 1-3 short sentences for someone reading it on their phone.
Be concrete: include names, dates, amounts, locations, action items if present.
No preamble — just the summary.

Email from: {email['from']}
Subject: {email['subject']}
Body: {email['body'][:1200]}"""

        try:
            import urllib.request as _urllib
            req_body = json.dumps({
                "model": "google/gemini-2.5-flash",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 150
            }).encode()
            req = _urllib.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=req_body,
                headers={
                    "Authorization": f"Bearer {self.openrouter_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://grasset.me",
                    "X-Title": "email-triage"
                },
                method="POST"
            )
            with _urllib.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
            return data['choices'][0]['message']['content'].strip()
        except Exception as e:
            print(f"Summarize error: {e}")
            return reason

    def archive_email(self, email_id: str):
        """Archive email by removing INBOX label"""
        if self.dry_run or self.no_archive:
            return

        try:
            self.gmail_api_call(lambda:
                self.gmail_service.users().messages().modify(
                    userId='me',
                    id=email_id,
                    body={'removeLabelIds': ['INBOX']}
                ).execute()
            )
        except Exception as e:
            print(f"Error archiving email {email_id}: {e}")

    def process_emails(self, days: int = 1, date: Optional[str] = None,
                       hours: Optional[int] = None) -> dict:
        """Main processing workflow"""
        if self.all_inbox:
            # Full inbox sweep: 2-year window, ignore processed state
            email_ids = self.get_inbox_emails(days=730, date=None, hours=None)
            self.processed_ids = set()  # Ignore state — reprocess everything
        else:
            email_ids = self.get_inbox_emails(days=days, date=date, hours=hours)
            self.processed_ids = set(self.state.get('processed_ids', []))

        new_email_ids = [eid for eid in email_ids if eid not in self.processed_ids]

        print(f"Processing {len(new_email_ids)} new emails ({len(email_ids)} total, {len(self.processed_ids)} already processed)")

        results = {
            'ARCHIVE': [],
            'KEEP': [],
            'ACTION': [],
            'READ': []
        }

        # If using hours mode, compute cutoff for filtering by actual received time
        hours_cutoff = None
        if hours is not None:
            hours_cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

        for i, email_id in enumerate(new_email_ids):
            if i % 50 == 0 and i > 0:
                print(f"  Processed {i}/{len(new_email_ids)} emails...")

            email = self.get_email_details(email_id)
            if not email:
                continue

            # Filter by actual received time when --hours is used
            if hours_cutoff and email.get('received_at'):
                if email['received_at'] < hours_cutoff:
                    self.processed_ids.add(email_id)
                    continue

            is_purchase, purchase_type, matched_items = self.detect_purchase(email)

            if is_purchase:
                print(f"Purchase email detected: {email['subject'][:50]}...")
                if matched_items:
                    self.update_shopping_items(matched_items, purchase_type)
                    reason = f"Purchase confirmation — matched {len(matched_items)} shopping item(s), status → {purchase_type}"
                else:
                    reason = f"Purchase confirmation — {purchase_type}"
                # Purchase confirmations are READ: summarize (amount/item/date) and archive
                classification = 'READ'
            else:
                classification, reason = self.classify_email_heuristic(email)
                if classification == 'UNCLEAR':
                    classification, reason = self.classify_email_ai(email, hint=reason)

            # READ: summarize then archive immediately
            if classification == 'READ':
                summary = self.summarize_for_read(email, reason)
                reason = summary  # Replace reason with actual summary
                self.archive_email(email_id)

            # Calendar invite handling — create event if ICS present
            calendar_event_created = None
            if email.get('ics'):
                ics_event = self.parse_ics(email['ics'])
                if ics_event and ics_event.get('method', '').upper() != 'CANCEL':
                    event_id = self.create_calendar_event_from_ics(ics_event, email)
                    if event_id:
                        calendar_event_created = f"📅 Added to calendar: {ics_event['summary']} ({ics_event['dtstart'].strftime('%b %-d, %-I:%M %p')})"

            email_info = {
                'id': email_id,
                'from': email['from'],
                'subject': email['subject'],
                'reason': reason,
                'calendar_event': calendar_event_created,
            }

            results[classification].append(email_info)

            if classification == 'ARCHIVE':
                self.archive_email(email_id)

            self.processed_ids.add(email_id)

        self.save_state()
        self.save_shopping_list()

        print(f"\nClassification complete:")
        print(f"  ACTION:  {len(results['ACTION'])} emails")
        print(f"  READ:    {len(results['READ'])} emails (summarized + archived)")
        print(f"  KEEP:    {len(results['KEEP'])} emails")
        print(f"  ARCHIVE: {len(results['ARCHIVE'])} emails")

        return results

    def generate_digest(self, results: dict, date: Optional[str] = None) -> str:
        """Generate markdown digest file and print Signal-ready block to stdout."""
        if date:
            digest_date = datetime.strptime(date, '%Y-%m-%d')
        else:
            digest_date = datetime.now()

        date_str = digest_date.strftime('%B %d, %Y')
        filename = f"email-digest-{digest_date.strftime('%Y-%m-%d')}.md"

        # --- Markdown digest (saved to file) ---
        md = f"# Email Triage — {date_str}\n\n"

        if results['ACTION']:
            md += f"## Needs Attention ({len(results['ACTION'])} emails)\n"
            for e in results['ACTION']:
                sender = extract_sender_name(e['from'])
                md += f"- **{sender}** — {e['subject']}\n  *{e['reason']}*\n"
            md += "\n"

        if results['READ']:
            md += f"## Read & Archived ({len(results['READ'])} emails)\n"
            for e in results['READ']:
                sender = extract_sender_name(e['from'])
                md += f"- **{sender}** — {e['subject']}\n  *{e['reason']}*\n"
            md += "\n"

        if results['KEEP']:
            md += f"## Left in Inbox ({len(results['KEEP'])} emails)\n"
            for e in results['KEEP']:
                sender = extract_sender_name(e['from'])
                md += f"- **{sender}** — {e['subject']}\n  *{e['reason']}*\n"
            md += "\n"

        if results['ARCHIVE']:
            md += f"## Archived ({len(results['ARCHIVE'])} emails)\n"
            for e in results['ARCHIVE']:
                sender = extract_sender_name(e['from'])
                md += f"- **{sender}** — {e['reason']}\n"
            md += "\n"

        digest_path = os.path.join(DIGEST_DIR, filename)
        os.makedirs(DIGEST_DIR, exist_ok=True)
        with open(digest_path, 'w') as f:
            f.write(md)
        print(f"Digest saved to {digest_path}")

        # --- Signal-ready block ---
        now_str = datetime.now().strftime('%-I:%M %p')
        total = len(results['ACTION']) + len(results['READ']) + len(results['KEEP']) + len(results['ARCHIVE'])

        lines = [f"📬 Email triage — {now_str}", ""]

        def fmt_email_line(e):
            sender = extract_sender_name(e['from'])
            lines = [f"• {sender} — \"{e['subject']}\"", f"  → {e['reason']}"]
            if e.get('calendar_event'):
                lines.append(f"  {e['calendar_event']}")
            return lines

        if results['ACTION']:
            lines.append(f"🔴 Needs your attention ({len(results['ACTION'])})")
            for e in results['ACTION']:
                lines.extend(fmt_email_line(e))
            lines.append("")

        if results['READ']:
            lines.append(f"📖 Read & archived ({len(results['READ'])})")
            for e in results['READ']:
                lines.extend(fmt_email_line(e))
            lines.append("")

        if results['KEEP']:
            lines.append(f"📥 Kept in inbox ({len(results['KEEP'])})")
            for e in results['KEEP']:
                lines.extend(fmt_email_line(e))
            lines.append("")

        if results['ARCHIVE']:
            lines.append(f"🗄️ Archived ({len(results['ARCHIVE'])})")
            for e in results['ARCHIVE']:
                sender = extract_sender_name(e['from'])
                lines.append(f"• {sender} — \"{e['subject']}\"")
                lines.append(f"  → {e['reason']}")
                if e.get('calendar_event'):
                    lines.append(f"  {e['calendar_event']}")
            lines.append("")

        if total == 0:
            lines.append("✅ Nothing new in the last window.")

        # --- Urgency summary (ACTION emails only) ---
        # Emit structured JSON for the cron agent to use when building the final Signal message
        if results['ACTION']:
            import json as _json
            action_data = [
                {"sender": extract_sender_name(e['from']), "subject": e['subject'], "reason": e['reason']}
                for e in results['ACTION']
            ]
            print("\nACTION_EMAILS_JSON_START")
            print(_json.dumps(action_data, indent=2))
            print("ACTION_EMAILS_JSON_END")

        signal_msg = "\n".join(lines).rstrip()

        print("\nSIGNAL_DIGEST_START")
        print(signal_msg)
        print("SIGNAL_DIGEST_END")

        return md


def main():
    parser = argparse.ArgumentParser(description='Gmail Email Triage')
    parser.add_argument('--dry-run', action='store_true', help='Preview without archiving')
    parser.add_argument('--no-archive', action='store_true', help='Generate digest without archiving')
    parser.add_argument('--days', type=int, default=1, help='Days to look back (default: 1)')
    parser.add_argument('--hours', type=int, help='Hours to look back (overrides --days)')
    parser.add_argument('--date', help='Specific date to process (YYYY-MM-DD)')
    parser.add_argument('--all', action='store_true', dest='all_inbox',
                        help='Process entire inbox (ignores processed state, uses 2-year window)')
    parser.add_argument('--verbose', action='store_true', help='Verbose output')

    args = parser.parse_args()

    triager = EmailTriager(dry_run=args.dry_run, no_archive=args.no_archive,
                           all_inbox=args.all_inbox)

    try:
        results = triager.process_emails(
            days=args.days,
            date=args.date,
            hours=args.hours
        )
        digest_content = triager.generate_digest(results, args.date)

        if args.dry_run:
            print("\n" + "=" * 50)
            print("DRY RUN — PREVIEW ONLY")
            print("=" * 50)
            print(digest_content)

    except KeyboardInterrupt:
        print("\nInterrupted by user")
        triager.save_state()
    except Exception as e:
        print(f"Error: {e}")
        triager.save_state()
        raise


if __name__ == '__main__':
    main()
