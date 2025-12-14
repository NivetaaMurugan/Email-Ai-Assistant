import streamlit as st
import os
import base64
import email
import email.utils
import email.header
import imaplib
import smtplib
import ssl
import time
import tempfile
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from langchain.chat_models import AzureChatOpenAI
import re
import mimetypes

load_dotenv()

EMAIL_CONFIGS = {
    "Cargoshakti SSL": {
        "IMAP_SERVER": "us2.imap.mailhostbox.com",
        "IMAP_PORT": 993,
        "SMTP_SERVER": "us2.smtp.mailhostbox.com",
        "SMTP_PORT": 587
    },
    "Cargoshakti NON-SSL": {
        "IMAP_SERVER": "imap.cargoshakti.com",
        "IMAP_PORT": 143,
        "SMTP_SERVER": "smtp.cargoshakti.com",
        "SMTP_PORT": 587
    }
}

SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'https://www.googleapis.com/auth/gmail.modify',
    'https://www.googleapis.com/auth/gmail.send'
]


def connect_imap(email_address, password, provider):
    try:
        config = EMAIL_CONFIGS[provider]
        if config["IMAP_PORT"] == 993:
            imap = imaplib.IMAP4_SSL(
                config["IMAP_SERVER"], config["IMAP_PORT"], timeout=15)
        else:
            imap = imaplib.IMAP4(
                config["IMAP_SERVER"], config["IMAP_PORT"], timeout=15)

        # Quick login test
        typ, data = imap.login(email_address, password)
        if typ != 'OK':
            raise Exception(
                f"IMAP login failed: {data[0].decode() if data else 'Unknown error'}")

        return imap
    except Exception as e:
        raise Exception(f"IMAP connection failed: {str(e)}")


def connect_smtp(email_address, password, provider):
    try:
        config = EMAIL_CONFIGS[provider]
        context = ssl.create_default_context()
        smtp = smtplib.SMTP(config["SMTP_SERVER"],
                            config["SMTP_PORT"], timeout=15)

        # Quick connection test
        smtp.ehlo()
        smtp.starttls(context=context)
        smtp.ehlo()
        smtp.login(email_address, password)

        return smtp
    except Exception as e:
        raise Exception(f"SMTP connection failed: {str(e)}")


def get_gmail_service():
    flow = InstalledAppFlow.from_client_secrets_file(
        'credentials.json', SCOPES)
    creds = flow.run_local_server(port=0)
    return build('gmail', 'v1', credentials=creds)


def extract_headers(msg_detail):
    headers = msg_detail['payload'].get('headers', [])
    subject = next((h['value'] for h in headers if h['name'] == 'Subject'), '')
    sender = next((h['value'] for h in headers if h['name'] == 'From'), '')
    date_str = next((h['value'] for h in headers if h['name'] == 'Date'), '')

    # Extract email address from sender field
    try:
        parsed_sender = email.utils.parseaddr(sender)
        sender_email = parsed_sender[1] if parsed_sender[1] else sender
    except Exception:
        sender_email = sender

    try:
        import pytz
        date_obj = email.utils.parsedate_to_datetime(date_str)
        if date_obj and date_obj.tzinfo is None:
            date_obj = pytz.utc.localize(date_obj)
        date_fmt = date_obj.strftime(
            '%Y-%m-%d %H:%M') if date_obj else date_str
    except Exception:
        date_fmt = date_str
    return subject, sender_email, date_fmt


def extract_attachments_gmail(gmail_service, msg_id):
    """Extract attachments from Gmail message"""
    try:
        msg = gmail_service.users().messages().get(userId='me', id=msg_id).execute()
        attachments = []

        def process_parts(parts):
            for part in parts:
                if part.get('filename'):
                    attachment_id = part.get('body', {}).get('attachmentId')
                    if attachment_id:
                        attachment_data = gmail_service.users().messages().attachments().get(
                            userId='me', messageId=msg_id, id=attachment_id
                        ).execute()
                        file_data = base64.urlsafe_b64decode(
                            attachment_data['data'])
                        attachments.append({
                            'filename': part['filename'],
                            'mimeType': part.get('mimeType', 'application/octet-stream'),
                            'size': part.get('body', {}).get('size', 0),
                            'data': file_data
                        })
                if 'parts' in part:
                    process_parts(part['parts'])

        if 'payload' in msg and 'parts' in msg['payload']:
            process_parts(msg['payload']['parts'])
        elif 'payload' in msg and msg['payload'].get('filename'):
            # Single attachment
            attachment_id = msg['payload'].get('body', {}).get('attachmentId')
            if attachment_id:
                attachment_data = gmail_service.users().messages().attachments().get(
                    userId='me', messageId=msg_id, id=attachment_id
                ).execute()
                file_data = base64.urlsafe_b64decode(attachment_data['data'])
                attachments.append({
                    'filename': msg['payload']['filename'],
                    'mimeType': msg['payload'].get('mimeType', 'application/octet-stream'),
                    'size': msg['payload'].get('body', {}).get('size', 0),
                    'data': file_data
                })

        return attachments
    except Exception as e:
        st.error(f"Error extracting attachments: {e}")
        return []


def extract_attachments_imap(imap, email_id):
    """Extract attachments from IMAP message"""
    try:
        typ, msg_data = imap.fetch(email_id, "(RFC822)")
        msg = email.message_from_bytes(msg_data[0][1])
        attachments = []

        for part in msg.walk():
            if part.get_content_maintype() == 'multipart':
                continue
            if part.get('Content-Disposition') is None:
                continue

            filename = part.get_filename()
            if filename:
                file_data = part.get_payload(decode=True)
                attachments.append({
                    'filename': filename,
                    'mimeType': part.get_content_type(),
                    'size': len(file_data),
                    'data': file_data
                })

        return attachments
    except Exception as e:
        st.error(f"Error extracting attachments: {e}")
        return []


def fetch_emails_gmail(gmail_service, max_results=20, page_token=None):
    # Use pageToken for pagination
    params = {'userId': 'me', 'maxResults': max_results}
    if page_token:
        params['pageToken'] = page_token

    response = gmail_service.users().messages().list(**params).execute()
    messages = response.get('messages', [])
    next_page_token = response.get('nextPageToken')
    email_list = []

    # Process emails in batches of 100 (Gmail API batch limit)
    if messages:
        batch_size = 100
        email_details = {}

        for i in range(0, len(messages), batch_size):
            batch_messages = messages[i:i + batch_size]
            batch = gmail_service.new_batch_http_request()

            def callback(request_id, response, exception):
                if exception is None:
                    email_details[request_id] = response

            for msg in batch_messages:
                batch.add(
                    gmail_service.users().messages().get(
                        userId='me', id=msg['id']),
                    callback=callback,
                    request_id=msg['id']
                )

            batch.execute()
        for msg in messages:
            msg_detail = email_details.get(msg['id'])
            if msg_detail:
                try:
                    subject, sender, date = extract_headers(msg_detail)
                    snippet = msg_detail.get('snippet', '')
                    has_attachments = False
                    if 'payload' in msg_detail:
                        def check_parts_for_attachments(parts):
                            nonlocal has_attachments
                            for part in parts:
                                if part.get('filename'):
                                    has_attachments = True
                                    return
                                if 'parts' in part:
                                    check_parts_for_attachments(part['parts'])

                        if 'parts' in msg_detail['payload']:
                            check_parts_for_attachments(
                                msg_detail['payload']['parts'])
                        elif msg_detail['payload'].get('filename'):
                            has_attachments = True

                    email_list.append({
                        'id': msg['id'],
                        'subject': subject,
                        'from': sender,
                        'date': date,
                        'snippet': snippet,
                        'has_attachments': has_attachments,
                        'attachments': []
                    })
                except Exception as e:
                    continue

    return email_list, next_page_token


def fetch_emails_imap(imap, max_results=20, snippet_length=500, start_index=0, quick_mode=False):
    imap.select("INBOX")

    # Get all email IDs first
    typ, data = imap.search(None, "ALL")
    if typ != 'OK':
        return [], 0

    all_email_ids = data[0].split()
    if not all_email_ids:
        return [], 0

    # Fetch more emails than requested to ensure we get the latest ones after sorting
    fetch_count = min(max_results * 3, len(all_email_ids))
    # Take the last N emails (most recent)
    email_ids = all_email_ids[-fetch_count:]

    emails = []
    batch_size = 10 if quick_mode else 5
    for i in range(0, len(email_ids), batch_size):
        batch_ids = email_ids[i:i + batch_size]
        for eid in batch_ids:  # Don't reverse here, we'll sort by date later
            try:
                # Fetch only headers first (BODY.PEEK[HEADER])
                typ, header_data = imap.fetch(eid, "(BODY.PEEK[HEADER])")
                if typ != 'OK' or not header_data or not header_data[0]:
                    continue

                # Parse headers
                headers = email.message_from_bytes(header_data[0][1])
                subject = headers.get("Subject", "")
                sender = headers.get("From", "")
                date_str = headers.get("Date", "")

                # Decode subject like Gmail does (handle encoded subjects)
                try:
                    if subject:
                        decoded_subject = email.header.decode_header(subject)
                        subject = ''.join([str(text, charset or 'utf-8') if isinstance(text, bytes) else text
                                           for text, charset in decoded_subject])
                except Exception:
                    pass

                # Parse and format date like Gmail does
                try:
                    import pytz
                    date_obj = email.utils.parsedate_to_datetime(date_str)
                    if date_obj and date_obj.tzinfo is None:
                        date_obj = pytz.utc.localize(date_obj)
                    date = date_obj.strftime(
                        '%Y-%m-%d %H:%M') if date_obj else date_str
                except Exception:
                    date = date_str

                # Extract email address from sender field
                try:
                    parsed_sender = email.utils.parseaddr(sender)
                    sender_email = parsed_sender[1] if parsed_sender[1] else sender
                except Exception:
                    sender_email = sender

                # Check for attachments using headers only
                has_attachments = False
                content_type = headers.get("Content-Type", "")
                if "multipart" in content_type.lower():
                    # For multipart, we need to check the body structure
                    typ, structure_data = imap.fetch(eid, "(BODYSTRUCTURE)")
                    if typ == 'OK' and structure_data:
                        structure_str = structure_data[0].decode()
                        if "filename" in structure_str.lower():
                            has_attachments = True

                # Get snippet (fetch only first part of body) - skip in quick mode
                snippet = ""
                if not quick_mode:
                    try:
                        typ, msg_data = imap.fetch(eid, "(RFC822)")
                        if typ == 'OK' and msg_data:
                            msg = email.message_from_bytes(msg_data[0][1])

                            # Extract text content like Gmail does
                            if msg.is_multipart():
                                for part in msg.walk():
                                    if part.get_content_type() == "text/plain":
                                        try:
                                            payload = part.get_payload(
                                                decode=True)
                                            if payload:
                                                text = payload.decode(
                                                    errors="ignore")
                                                # Clean up the text and find meaningful content
                                                lines = text.split('\n')
                                                for line in lines:
                                                    line = line.strip()
                                                    # Skip empty lines, quoted text, headers, and very short lines
                                                    if (line and
                                                        not line.startswith('>') and
                                                        not line.startswith('From:') and
                                                        not line.startswith('To:') and
                                                        not line.startswith('Subject:') and
                                                        not line.startswith('Date:') and
                                                        not line.startswith('Sent:') and
                                                        not line.startswith('Received:') and
                                                            len(line) > 10):
                                                        snippet = line[:snippet_length]
                                                        break
                                                if snippet:
                                                    break
                                        except Exception:
                                            continue
                            else:
                                # Single part message
                                try:
                                    payload = msg.get_payload(decode=True)
                                    if payload:
                                        text = payload.decode(errors="ignore")
                                        lines = text.split('\n')
                                        for line in lines:
                                            line = line.strip()
                                            if (line and
                                                not line.startswith('>') and
                                                not line.startswith('From:') and
                                                not line.startswith('To:') and
                                                not line.startswith('Subject:') and
                                                not line.startswith('Date:') and
                                                    len(line) > 10):
                                                snippet = line[:snippet_length]
                                                break
                                except Exception:
                                    pass
                    except Exception:
                        pass

                emails.append({
                    "id": eid.decode(),
                    "subject": subject,
                    "from": sender_email,
                    "date": date,
                    "snippet": snippet,
                    "has_attachments": has_attachments,
                    "attachments": []
                })

            except Exception as e:
                continue

    def parse_date_for_sorting(date_str):
        try:
            date_obj = email.utils.parsedate_to_datetime(date_str)
            if date_obj and date_obj.tzinfo is None:
                import pytz
                date_obj = pytz.utc.localize(date_obj)
            return date_obj
        except Exception:
            # Return a very old date for unparseable dates
            import datetime
            return datetime.datetime(1900, 1, 1)
    emails.sort(key=lambda x: parse_date_for_sorting(x['date']), reverse=True)
    emails = emails[:max_results]

    next_start_index = start_index + len(emails)

    return emails, next_start_index


def send_email_gmail_api(gmail_service, to, subject, body):
    raw_msg = base64.urlsafe_b64encode(
        f"To: {to}\nSubject: {subject}\n\n{body}".encode('utf-8')
    ).decode('utf-8')
    gmail_service.users().messages().send(
        userId='me', body={'raw': raw_msg}).execute()


def send_email_smtp_with_sent_copy(smtp, imap, from_addr, to, subject, body):
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    import time
    msg = MIMEMultipart()
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    smtp.sendmail(from_addr, to, msg.as_string())
    # Append to Sent folder
    try:
        imap.append('Sent', '', imaplib.Time2Internaldate(
            time.time()), msg.as_bytes())
    except Exception:
        # Try 'Sent Mail' or 'Sent Items' if 'Sent' fails
        for sent_folder in ["Sent Mail", "Sent Items"]:
            try:
                imap.append(sent_folder, '', imaplib.Time2Internaldate(
                    time.time()), msg.as_bytes())
                break
            except Exception:
                continue


def query_gpt(emails, user_input, user_name):
    email_contexts = []
    for e in emails:
        attachment_info = ""
        if e['attachments']:
            attachment_names = [att['filename'] for att in e['attachments']]
            attachment_info = f"\nAttachments: {', '.join(attachment_names)}"

        email_contexts.append(
            f"From: {e['from']}\nSubject: {e['subject']}\nSnippet: {e['snippet']}\nDate: {e['date']}{attachment_info}"
        )

    context = "\n\n".join(email_contexts)

    prompt = f"""
You are an AI email assistant helping {user_name}, who is the signed-in email user.

Your task is to:
- Either summarize or answer questions about recent emails (shown below),
- OR, if the user wants to send an email, return the email in this format:

TO: recipient@example.com  
SUBJECT: Email subject  
BODY:  
[Professionally written email content] 
Email message body here...  

- If it's a question or task, respond normally.

IMPORTANT: When discussing or referencing emails, always display them in this format:
📧 **From:** sender@example.com
📝 **Subject:** Email subject line
📄 **Snippet:** Brief preview of email content
📅 **Date:** Email date

Always end the BODY with:  
Best regards,  
{user_name}

Never say "your name" or "[your name]" — always use the real name: {user_name}
- Make sure the content is always professional, concise, and respectful — but DO NOT include generic phrases or template examples in your reply.

- If the user is asking about recent emails or for inbox help, answer accordingly based on the provided emails and always show the email details in the format above.

- If the user asks about attachments or downloading files, inform them that they can:
  1. Check the sidebar for emails with attachments (marked with 📎)
  2. Select an email with attachments from the dropdown
  3. Click "View Attachments" to see and download files

Here are recent emails:
{context}

User's message: {user_input}
"""
    llm = AzureChatOpenAI(
        openai_api_key=os.getenv("AZURE_OPENAI_API_KEY"),
        azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
        openai_api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
        deployment_name=os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME"),
        temperature=0.5
    )
    return llm.predict(prompt)


def parse_email_response(response_text):
    import re
    match = re.search(
        r"TO:\s*(.+?)\nSUBJECT:\s*(.+?)\nBODY:\s*(.*)", response_text, re.DOTALL)
    if match:
        return {
            "to": match.group(1).strip(),
            "subject": match.group(2).strip(),
            "body": match.group(3).strip()
        }
    return None


def create_download_button(attachment_data, filename):
    """Create a download button for an attachment"""
    try:
        # Determine file extension
        mime_type = attachment_data.get('mimeType', 'application/octet-stream')
        extension = mimetypes.guess_extension(mime_type) or ''

        # Create a safe filename
        safe_filename = "".join(
            c for c in filename if c.isalnum() or c in (' ', '-', '_', '.')).rstrip()
        if not safe_filename.endswith(extension):
            safe_filename += extension

        # Create download button
        st.download_button(
            label=f"📎 Download {safe_filename}",
            data=attachment_data['data'],
            file_name=safe_filename,
            mime=mime_type,
            key=f"download_{filename}_{time.time()}"
        )
    except Exception as e:
        st.error(f"Error creating download button for {filename}: {e}")


def display_email_attachments(email_id, email_backend, gmail_service=None, imap=None):
    """Display attachments for a specific email"""
    if email_backend == "gmail" and gmail_service:
        attachments = extract_attachments_gmail(gmail_service, email_id)
    elif email_backend == "imap" and imap:
        attachments = extract_attachments_imap(imap, email_id)
    else:
        return

    if attachments:
        st.markdown("📎 Attachments:")
        for attachment in attachments:
            col1, col2 = st.columns([3, 1])
            with col1:
                st.write(
                    f"📄 {attachment['filename']} ({attachment['size']} bytes)")
            with col2:
                create_download_button(attachment, attachment['filename'])
    else:
        st.info("No attachments found for this email.")


st.set_page_config("📧 Gmail/IMAP Chat AI Assistant", layout="wide")

# Initialize session state variables
if "chat_history" not in st.session_state:
    st.session_state.chat_history = []
if "all_emails" not in st.session_state:
    st.session_state.all_emails = None
if "email_backend" not in st.session_state:
    st.session_state.email_backend = None
if "error_message" not in st.session_state:
    st.session_state.error_message = None
if "user_name" not in st.session_state:
    st.session_state.user_name = ""
if "selected_email" not in st.session_state:
    st.session_state.selected_email = None
if "show_attachments" not in st.session_state:
    st.session_state.show_attachments = False
if "show_attachments_list" not in st.session_state:
    st.session_state.show_attachments_list = False
if "gmail_page_token" not in st.session_state:
    st.session_state.gmail_page_token = None
if "imap_start_index" not in st.session_state:
    st.session_state.imap_start_index = 0

st.markdown("<h1 style='text-align: center;'>📬 Email Chat AI Assistant</h1>",
            unsafe_allow_html=True)
with st.sidebar:
    st.markdown(" ✉ Email Login")
    st.session_state.user_name = st.text_input(
        "Your Name (for signature and greeting)", value=st.session_state.user_name)
    if st.session_state.user_name:
        st.markdown(f"Welcome, {st.session_state.user_name}!")
    st.markdown("---")
    st.markdown("📊 *Email Fetch Settings*")
    email_limit = st.number_input(
        "Number of emails to fetch:",
        min_value=10,
        max_value=1000,
        value=50,
        step=10,
        help="Higher numbers fetch more emails but take longer to load"
    )

    use_gmail = st.radio("Choose provider:", [
                         "Gmail", "Custom Provider (IMAP/SMTP)"])
    if use_gmail == "Custom Provider (IMAP/SMTP)":
        st.info(
            "💡 **Performance Tip:** IMAP/SMTP shows email snippets by default for better email preview.")
        email_address = st.text_input("📧 Email address")
        password = st.text_input("🔒 Password", type="password")
        provider = st.selectbox("🌐 Provider", list(EMAIL_CONFIGS.keys()))

        connect_imap_clicked = st.button("🔗 Connect to IMAP/SMTP")
        connect_gmail_clicked = False
    else:
        email_address = password = provider = None
        connect_gmail_clicked = st.button("🔗 Connect to Gmail")
        connect_imap_clicked = False

    # --- Load More Emails Button in Sidebar ---
    if st.session_state.all_emails:
        st.markdown("---")
        st.markdown("📧 *Email Management*")

        # Show current email count
        current_count = len(st.session_state.all_emails)
        st.markdown(f"📊 Currently loaded: **{current_count}** emails")

        # Load more emails button
        if st.button("📥 Load More Emails", key="load_more_emails"):
            if st.session_state.email_backend == "gmail" and "gmail_service" in st.session_state:
                with st.spinner(f"Loading {email_limit} more emails..."):
                    if st.session_state.gmail_page_token:
                        new_emails, next_token = fetch_emails_gmail(
                            st.session_state.gmail_service,
                            max_results=email_limit,
                            page_token=st.session_state.gmail_page_token
                        )
                        st.session_state.all_emails.extend(new_emails)
                        st.session_state.gmail_page_token = next_token
                        st.success(
                            f"✅ Loaded {len(new_emails)} additional emails!")
                        st.rerun()
                    else:
                        st.warning("⚠ No more emails to load!")
            elif st.session_state.email_backend == "imap" and "imap" in st.session_state:
                with st.spinner(f"Loading {email_limit} more emails..."):
                    new_emails, end_index = fetch_emails_imap(
                        st.session_state.imap,
                        max_results=email_limit,
                        snippet_length=500,
                        start_index=st.session_state.imap_start_index,
                        quick_mode=False
                    )
                    if new_emails:
                        st.session_state.all_emails.extend(new_emails)
                        st.session_state.imap_start_index = end_index
                        st.success(
                            f"✅ Loaded {len(new_emails)} additional emails!")
                        st.rerun()
                    else:
                        st.warning("⚠ No more emails to load!")

    # --- Attachments Button in Sidebar ---
    if st.session_state.all_emails:
        emails_with_attachments = [
            e for e in st.session_state.all_emails if e.get('has_attachments', False)]
        if emails_with_attachments:
            st.markdown("---")
            st.markdown("📎 *Attachments*")
            if st.button("📎 View All Attachments", key="view_all_attachments_sidebar"):
                st.session_state.show_attachments_list = True
                st.rerun()

# --- Email Connection Logic ---
progress_bar = None
if use_gmail == "Gmail" and connect_gmail_clicked:
    try:
        progress_bar = st.progress(0, text="Connecting to Gmail...")
        gmail_service = get_gmail_service()
        progress_bar.progress(30, text="Fetching emails...")
        emails, next_token = fetch_emails_gmail(
            gmail_service, max_results=email_limit)
        st.session_state.all_emails = emails
        st.session_state.gmail_page_token = next_token

        # Show actual vs requested count
        actual_count = len(emails)
        if actual_count < email_limit:
            st.info(
                f"📊 Requested {email_limit} emails, but only {actual_count} were successfully loaded. This is normal if some emails couldn't be processed.")
        progress_bar.progress(100, text="Connected!")
        st.session_state.email_backend = "gmail"
        st.session_state.gmail_service = gmail_service
        st.session_state.error_message = None
        st.success("✅ Connected to Gmail!")
    except Exception as e:
        st.session_state.error_message = f"⚠ Gmail connection failed: {e}"
        st.error(st.session_state.error_message)
    finally:
        if progress_bar:
            progress_bar.empty()
elif use_gmail == "Custom Provider (IMAP/SMTP)" and connect_imap_clicked:
    try:
        progress_bar = st.progress(0, text="Connecting to IMAP...")
        imap = connect_imap(email_address, password, provider)
        progress_bar.progress(25, text="Connecting to SMTP...")
        smtp = connect_smtp(email_address, password, provider)
        progress_bar.progress(50, text=f"Fetching {email_limit} emails...")
        emails, end_index = fetch_emails_imap(
            imap, max_results=email_limit, snippet_length=500, quick_mode=False)

        # Show debug info about email dates
        if emails:
            try:
                import datetime
                dates = []
                for email in emails:
                    try:
                        date_obj = email.utils.parsedate_to_datetime(
                            email['date'])
                        if date_obj:
                            dates.append(date_obj)
                    except:
                        pass

                if dates:
                    latest_date = max(dates)
                    oldest_date = min(dates)
                    st.info(
                        f"📅 Fetched emails from {oldest_date.strftime('%Y-%m-%d')} to {latest_date.strftime('%Y-%m-%d')} (newest first)")
            except Exception:
                pass
        st.session_state.all_emails = emails
        st.session_state.imap_start_index = end_index
        progress_bar.progress(100, text="Connected!")
        st.session_state.email_backend = "imap"
        st.session_state.imap = imap
        st.session_state.smtp = smtp
        st.session_state.email_address = email_address
        st.session_state.error_message = None
        st.success(f"✅ Connected to IMAP/SMTP! Loaded {len(emails)} emails.")
    except Exception as e:
        st.session_state.error_message = f"⚠ IMAP/SMTP connection failed: {e}"
        st.error(st.session_state.error_message)
    finally:
        if progress_bar:
            progress_bar.empty()

# --- Centered Chat UI ---
left, center, right = st.columns([1, 2, 1])

with center:
    st.markdown(
        """
        <style>
        .centered-chat {
            max-width: 600px;
            margin-left: auto;
            margin-right: auto;
            padding: 0 0 0 0;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.markdown('<div class="centered-chat">', unsafe_allow_html=True)

    # --- All Attachments Display Section (Only shown when button is clicked) ---
    if st.session_state.show_attachments_list and st.session_state.all_emails:
        emails_with_attachments = [
            e for e in st.session_state.all_emails if e.get('has_attachments', False)]

        if emails_with_attachments:
            st.markdown("---")
            st.markdown("## 📎 All Email Attachments")
            st.markdown(
                f"📧 {len(emails_with_attachments)} emails with attachments found")

            # Collect all attachments from all emails
            all_attachments = []

            for e in emails_with_attachments:
                if st.session_state.email_backend == "gmail" and "gmail_service" in st.session_state:
                    attachments = extract_attachments_gmail(
                        st.session_state.gmail_service, e['id'])
                elif st.session_state.email_backend == "imap" and "imap" in st.session_state:
                    attachments = extract_attachments_imap(
                        st.session_state.imap, e['id'])
                else:
                    attachments = []

                for attachment in attachments:
                    attachment['email_subject'] = e['subject']
                    attachment['email_from'] = e['from']
                    attachment['email_date'] = e['date']
                    all_attachments.append(attachment)

            # Display all attachments with download buttons
            if all_attachments:
                st.markdown(
                    f"📎 *Total attachments found:* {len(all_attachments)}")

                for i, attachment in enumerate(all_attachments):
                    with st.expander(f"📄 {attachment['filename']} ({attachment['size']} bytes)", expanded=False):
                        st.markdown(
                            f"*From Email:* {attachment['email_subject']}")
                        st.markdown(f"*Sender:* {attachment['email_from']}")
                        st.markdown(f"*Date:* {attachment['email_date']}")
                        st.markdown(f"*File Type:* {attachment['mimeType']}")

                        # Download button
                        create_download_button(
                            attachment, attachment['filename'])
            else:
                st.info("No attachments found in the emails.")

            # Back button to hide the attachments list
            if st.button("← Back to Chat"):
                st.session_state.show_attachments_list = False
                st.rerun()

            st.markdown("---")

    st.markdown("## 🤖 Chat with AI Assistant")
    user_input = st.chat_input(
        "💬 Type your request (e.g., ask about emails or send an email)...")

    if st.session_state.error_message:
        st.markdown(
            f"<div style='color: #ff4b4b; background: #2d2d2d; padding: 10px; border-radius: 8px; margin-bottom: 10px;'> {st.session_state.error_message} </div>", unsafe_allow_html=True)

    if user_input and st.session_state.all_emails:
        with st.spinner("🧠 AI is thinking..."):
            progress_bar = st.progress(0, text="Preparing AI response...")
            # Use the entered user_name for signature, fallback to email or Gmail User
            user_name = st.session_state.user_name.strip() or (st.session_state.email_address if (
                "email_backend" in st.session_state and st.session_state.email_backend == "imap") else "Gmail User")
            try:
                reply = query_gpt(st.session_state.all_emails,
                                  user_input, user_name)
                progress_bar.progress(70, text="Parsing response...")
                email_data = parse_email_response(reply)
                if email_data:
                    try:
                        if st.session_state.email_backend == "gmail":
                            send_email_gmail_api(
                                st.session_state.gmail_service, email_data['to'], email_data['subject'], email_data['body'])
                        else:
                            send_email_smtp_with_sent_copy(
                                st.session_state.smtp, st.session_state.imap,
                                st.session_state.email_address,
                                email_data['to'], email_data['subject'], email_data['body']
                            )
                        reply = f"✅ **Email sent successfully!**\n\n📧 **To:** {email_data['to']}\n📝 **Subject:** {email_data['subject']}\n\nYour email has been delivered successfully."
                    except Exception as e:
                        reply = f"⚠ **Failed to send email:** {e}"
                st.session_state.chat_history.append(
                    (user_input, reply, False))
                st.session_state.error_message = None
            except Exception as e:
                error_msg = f"⚠ AI error: {e}"
                st.session_state.chat_history.append(
                    (user_input, error_msg, True))
                st.session_state.error_message = error_msg
            finally:
                if progress_bar:
                    progress_bar.empty()

    # --- Chat Bubbles ---
    for user_q, bot_a, is_error in reversed(st.session_state.chat_history):
        with st.container():
            st.markdown(
                f"<div style='background: #23272f; color: #fff; padding: 10px 16px; border-radius: 12px 12px 0 12px; margin-bottom: 4px; max-width: 70%; margin-left: auto; text-align: right;'>🙋‍♂ {user_q}</div>", unsafe_allow_html=True)
            if is_error:
                st.markdown(
                    f"<div style='background: #ff4b4b; color: #fff; padding: 10px 16px; border-radius: 0 12px 12px 12px; margin-bottom: 16px; max-width: 70%; margin-right: auto; text-align: left;'>🤖 {bot_a}</div>", unsafe_allow_html=True)
            else:
                st.markdown(
                    f"<div style='background: #2d2d2d; color: #fff; padding: 10px 16px; border-radius: 0 12px 12px 12px; margin-bottom: 16px; max-width: 70%; margin-right: auto; text-align: left;'>🤖 {bot_a}</div>", unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)
