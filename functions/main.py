import os
import re
import io
import csv
import time
import uuid
import unicodedata
import firebase_admin
from firebase_functions import https_fn, options
from slack_bolt import App
from slack_bolt.adapter.flask import SlackRequestHandler
from slack_sdk import WebClient
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from datetime import datetime, timedelta

# --- 1. Initialization ---

firebase_admin.initialize_app()

# Create WebClient with retry handlers and longer timeout
slack_client = WebClient(
    token=os.environ.get("SLACK_BOT_TOKEN") or "dummy-token-for-deploy",
    timeout=60  # Increase timeout to 60 seconds per request
)
# Add retry handler for rate limits and transient errors
slack_client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=3))

app = App(
    client=slack_client,
    signing_secret=os.environ.get("SLACK_SIGNING_SECRET") or "dummy-secret-for-deploy",
    token_verification_enabled=False
)

handler = SlackRequestHandler(app)

# --- Configuration ---
DAILY_THREAD_CHANNEL_ID = "C09Q0F72G3W"
MY_USER_ID = "U06T9PYEJ7K"
MY_DISPLAY_NAME = "TriTDD"  # Part of display name to match

# Japanese day of week mapping
JAPANESE_DAYS = {
    0: "月",  # Monday
    1: "火",  # Tuesday
    2: "水",  # Wednesday
    3: "木",  # Thursday
    4: "金",  # Friday
    5: "土",  # Saturday
    6: "日",  # Sunday
}

# --- 2. Firebase Function ---

@https_fn.on_request(
    secrets=["SLACK_SIGNING_SECRET", "SLACK_BOT_TOKEN"],
    region="us-central1",
    timeout_sec=120,  # 2 minutes - enough with retry logic
    memory=options.MemoryOption.MB_256,  # Default memory to reduce cost
    max_instances=10  # Cost guard against runaway loops - headroom for Slack retries
)
def slack_events(req):
    # Generate unique request ID for this invocation
    request_id = str(uuid.uuid4())[:8]  # Short 8-char ID

    # Log ALL incoming requests to see what's triggering invocations
    try:
        body = req.get_json(silent=True) or {}
        event_type = body.get("type", "unknown")

        if event_type == "event_callback":
            inner_event = body.get("event", {})
            inner_type = inner_event.get("type", "unknown")
            user = inner_event.get("user", "N/A")
            channel = inner_event.get("channel", "N/A")
            print(f"[INVOCATION:{request_id}] type={inner_type}, user={user}, channel={channel}")
        elif event_type == "url_verification":
            print(f"[INVOCATION:{request_id}] type=url_verification (Slack challenge)")
        else:
            print(f"[INVOCATION:{request_id}] type={event_type}, body_keys={list(body.keys())}")
    except Exception as e:
        print(f"[INVOCATION:{request_id}] Could not parse request: {e}")

    return handler.handle(req)


# --- 3. Helper Functions ---

def retry_api_call(func, max_retries=3, initial_delay=1):
    """
    Retry an API call with exponential backoff.
    Handles transient errors like timeout and incomplete reads.
    """
    last_error = None
    for attempt in range(max_retries):
        try:
            return func()
        except Exception as e:
            error_str = str(e).lower()
            # Check if it's a transient error worth retrying
            is_transient = any(msg in error_str for msg in [
                'timed out', 'timeout', 'incompleteread',
                'connection', 'reset', 'broken pipe'
            ])

            if is_transient and attempt < max_retries - 1:
                delay = initial_delay * (2 ** attempt)  # Exponential backoff
                print(f"Retry {attempt + 1}/{max_retries} after {delay}s: {e}")
                time.sleep(delay)
                last_error = e
            else:
                raise e
    raise last_error


def parse_date_range(text):
    """
    Parse date range from user command.
    Supports:
    - "12/1 to 12/29" or "12/1-12/29"
    - "this week"
    - "last week"
    Returns (start_date, end_date) as datetime objects, or None if parsing fails.
    """
    text = text.lower()
    today = datetime.now()

    # Handle "this week"
    if "this week" in text:
        # Monday of this week
        start = today - timedelta(days=today.weekday())
        end = today
        return (start, end)

    # Handle "last week"
    if "last week" in text:
        # Monday of last week
        start = today - timedelta(days=today.weekday() + 7)
        end = start + timedelta(days=6)  # Sunday of last week
        return (start, end)

    # Handle date range like "12/1 to 12/29", "12/1-12/29", "12/1 ~ 12/29", etc.
    # Supported separators: to, -, ~, _, –, —
    pattern = r'(\d{1,2}/\d{1,2})\s*(?:to|[-~_–—])\s*(\d{1,2}/\d{1,2})'
    match = re.search(pattern, text)

    if match:
        year = today.year
        try:
            start_str = match.group(1)
            end_str = match.group(2)
            start = datetime.strptime(f"{year}/{start_str}", "%Y/%m/%d")
            end = datetime.strptime(f"{year}/{end_str}", "%Y/%m/%d")
            return (start, end)
        except ValueError:
            return None

    return None


def find_daily_thread(client, channel_id, target_date):
    """
    Find the boss's daily thread for a specific date.
    Threads are titled like "12/29", "12/29 (Mon)" or "12/29（月）"
    Returns the thread_ts if found, None otherwise.
    """
    # Format the date to match thread title patterns
    month = target_date.month
    day = target_date.day
    # Match thread title format: "12/25", "12/25 (Thu)" or "12/25（月）"
    # - (?!\d) ensures no digit after day (12/1 won't match 12/19)
    # The day-of-week suffix is optional: threads are often titled with the
    # bare date. Restricting the search to the first line (below) is what
    # keeps dates in task content like "*sandbox 10/8 (Pending)" from matching.
    date_regex = re.compile(rf'{month}/{day}(?!\d)')

    try:
        # Search messages in batches to avoid timeout on large channels
        cursor = None
        max_pages = 5  # Limit pagination to avoid excessive API calls

        for _ in range(max_pages):
            # Use retry logic for API call
            result = retry_api_call(
                lambda c=cursor: client.conversations_history(
                    channel=channel_id,
                    limit=50,  # Smaller batches to avoid timeout
                    cursor=c
                )
            )

            messages = result.get("messages", [])

            for msg in messages:
                # Daily threads open with the date on their first line, while
                # task content never does - so only that line is searched.
                # NFKC folds the full-width digits a Japanese IME produces
                # ("8/2９") down to ASCII so they match too.
                first_line = msg.get("text", "").split('\n', 1)[0]
                first_line = unicodedata.normalize("NFKC", first_line)

                if date_regex.search(first_line):
                    return msg.get("ts")

            # Check if there are more messages
            cursor = result.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        return None

    except Exception as e:
        print(f"Error finding daily thread: {e}")
        return None


def find_user_reply_in_thread(client, channel_id, thread_ts, user_id):
    """
    Find the user's reply in a thread.
    Returns the message text if found, None otherwise.
    """
    try:
        # Use pagination to handle large threads
        cursor = None
        is_first_page = True

        while True:
            # Use retry logic for API call
            result = retry_api_call(
                lambda c=cursor: client.conversations_replies(
                    channel=channel_id,
                    ts=thread_ts,
                    limit=50,  # Smaller batches to avoid timeout
                    cursor=c
                )
            )

            messages = result.get("messages", [])

            # Skip the first message (parent) only on the first page
            start_idx = 1 if is_first_page else 0
            is_first_page = False

            for msg in messages[start_idx:]:
                msg_user = msg.get("user")

                if msg_user == user_id:
                    return msg.get("text", "")

            # Check if there are more messages
            cursor = result.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        return None

    except Exception as e:
        print(f"Error finding user reply: {e}")
        return None


def clean_slack_formatting(text):
    """
    Clean Slack's special formatting from text.
    - Converts <URL|display text> to just display text
    - Removes :emoji: codes
    - Removes <@USER_ID> mentions
    """
    # Convert Slack links <URL|text> to just text
    # Pattern: <https://...|display text> -> display text
    text = re.sub(r'<https?://[^|>]+\|([^>]+)>', r'\1', text)

    # Remove plain URLs <https://...>
    text = re.sub(r'<https?://[^>]+>', '', text)

    # Remove user mentions <@U12345>
    text = re.sub(r'<@[A-Z0-9]+>', '', text)

    # Remove :emoji: codes
    text = re.sub(r':[a-z_]+:', '', text)

    return text.strip()


def extract_task_code(line):
    """
    Extract task in short format:
    - "Fix 12/BCLIST-689 Annaj (Trí)" -> "Fix BCLIST-689"
    - "RV 16/BCLIST-702 Phantomime" -> "RV BCLIST-702"
    - "Code A2BLIST-70" -> "Code A2BLIST-70"
    - "New task (maybe)" -> "New task (maybe)" (no code, keep whole line)
    """
    # Remove trailing assignee like "(Trí)", "(Quyên)" at the end
    line = re.sub(r'\s*\([^)]*\)\s*$', '', line).strip()

    # Pattern to find task codes: BCLIST-XXX, A2BLIST-XXX, etc.
    code_pattern = r'((?:BC|A2B)LIST-\d+)'
    code_match = re.search(code_pattern, line)

    if code_match:
        code = code_match.group(1)

        # Look for action prefix before the code (Fix, RV, Code, QA, Testsheet, Hotfix, etc.)
        # Pattern: action word at start or after bullet, before the code
        prefix_pattern = r'^(Fix|RV|Code|QA|Testsheet|Hotfix|Review|Do|Delete)?\s*'
        prefix_match = re.match(prefix_pattern, line, re.IGNORECASE)

        prefix = ""
        if prefix_match and prefix_match.group(1):
            prefix = prefix_match.group(1) + " "

        return f"{prefix}{code}".strip()
    else:
        # No code found, return the whole line (cleaned)
        # Remove leading numbers like "9/" or "16/"
        line = re.sub(r'^\d+/', '', line)
        return line.strip()


def parse_tasks_from_reply(reply_text):
    """
    Extract tasks from the user's reply.
    Looks for the "Today:" section and extracts task items.
    Returns a list of task strings.
    """
    if not reply_text:
        return []

    # First, clean Slack formatting
    reply_text = clean_slack_formatting(reply_text)

    tasks = []

    # Find the "Today:" or "Today" section
    parts = re.split(r'today\s*:?\s*', reply_text, flags=re.IGNORECASE)

    if len(parts) > 1:
        today_section = parts[1]

        # Split by "Yesterday" to get only today's tasks
        today_section = re.split(r'yesterday', today_section, flags=re.IGNORECASE)[0]

        # Extract bullet points or lines
        lines = today_section.strip().split('\n')

        for line in lines:
            line = line.strip()
            # Remove bullet point markers
            line = re.sub(r'^[\•\-\*\◦\▪\►]\s*', '', line)

            if line and not line.startswith('@'):
                task = extract_task_code(line)

                if task and len(task) > 1:
                    tasks.append(task)

    return tasks


def format_tasks_for_timesheet(tasks):
    """
    Format tasks into the timesheet format.
    E.g., "開発 Review BCLIST-407, Delete Nonnon"
    """
    if not tasks:
        return "開発 Empty or day off"

    # Join tasks with comma
    tasks_str = ", ".join(tasks)
    return f"開発 {tasks_str}"


def create_timesheet_csv(data_rows, start_date, end_date):
    """
    Create a CSV file in memory with the timesheet data.
    Returns (filename, csv_content_bytes).
    """
    # Define headers
    headers = [
        "日付", "曜日", "対象サービス", "プロジェクト略称", "作業担当者",
        "開始時", "終了時", "休憩時", "実働時", "作業場", "作業名称"
    ]

    # Create CSV in memory
    output = io.StringIO()
    writer = csv.writer(output)

    # Write headers
    writer.writerow(headers)

    # Write data rows
    for row in data_rows:
        writer.writerow(row)

    # Get CSV content
    csv_content = output.getvalue()
    output.close()

    # Generate filename
    filename = f"Timesheet_{start_date.strftime('%Y-%m-%d')}_to_{end_date.strftime('%Y-%m-%d')}.csv"

    return filename, csv_content.encode('utf-8-sig')  # utf-8-sig for Excel compatibility


def generate_timesheet_data(client, channel_id, user_id, start_date, end_date, user_name):
    """
    Generate timesheet data for the given date range.
    Returns a list of rows for the spreadsheet.
    """
    rows = []
    current_date = start_date

    while current_date <= end_date:
        # Skip weekends (Saturday=5, Sunday=6)
        if current_date.weekday() < 5:
            date_str = current_date.strftime("%Y/%m/%d")
            day_of_week = JAPANESE_DAYS[current_date.weekday()]

            # Find the daily thread
            thread_ts = find_daily_thread(client, channel_id, current_date)

            tasks_str = "開発 Empty or day off"

            if thread_ts:
                # Find user's reply in the thread
                reply_text = find_user_reply_in_thread(client, channel_id, thread_ts, user_id)

                if reply_text:
                    # Parse tasks from reply
                    tasks = parse_tasks_from_reply(reply_text)
                    tasks_str = format_tasks_for_timesheet(tasks)

            # Row 1: MTG
            row1 = [
                date_str, day_of_week, "新規事業", "bcr_BuyeeConnect-2-4", user_name,
                "8:00", "8:30", "0:00", "0:30", "ベトナム", "MTG"
            ]

            # Row 2: Development work
            row2 = [
                date_str, day_of_week, "新規事業", "bcr_BuyeeConnect-2-4", user_name,
                "8:30", "17:00", "1:00", "7:30", "ベトナム", tasks_str
            ]

            rows.append(row1)
            rows.append(row2)

        current_date += timedelta(days=1)

    return rows


# --- 4. Helper for reactions ---

def add_reaction_safe(client, channel, timestamp, emoji="white_check_mark"):
    """
    Safely add a reaction to a message.
    Returns True if successful, False if message doesn't exist or error.
    """
    try:
        client.reactions_add(channel=channel, timestamp=timestamp, name=emoji)
        return True
    except Exception as e:
        print(f"Could not add reaction: {e}")
        return False


# --- 5. The "Commander" (Listens for @Jarvis) ---

@app.event("app_mention")
def handle_app_mention(body, say):
    """
    Handle @Cục cưng mentions.
    Supports:
    - "@Cục cưng timesheet 12/1 to 12/29"
    - "@Cục cưng timesheet this week"
    - "@Cục cưng timesheet last week"
    """
    text = body["event"].get("text", "")
    user_id = body["event"].get("user")
    channel_id = body["event"].get("channel")  # Get channel where @Jarvis was mentioned
    message_ts = body["event"].get("ts")  # Timestamp of the mention message

    print(f"Received app mention from {user_id} in channel {channel_id}: {text}")

    # Check if requesting timesheet
    if "timesheet" in text.lower():
        try:
            # Parse date range
            date_range = parse_date_range(text)

            if not date_range:
                say(
                    channel=user_id,
                    text="Ui, cục cưng không hiểu ngày tháng rồi 🥺\n\n"
                         "Thử lại nha:\n"
                         "• `@Cục cưng timesheet 12/1 to 12/29`\n"
                         "• `@Cục cưng timesheet this week`\n"
                         "• `@Cục cưng timesheet last week`"
                )
                return

            start_date, end_date = date_range

            # Send initial message
            say(
                channel=user_id,
                text=f"🍀 Cục cưng đang làm timesheet từ {start_date.strftime('%d/%m')} đến {end_date.strftime('%d/%m')} nha~\n"
                     f"Đợi tí, cục cưng tìm reply của bạn trong các thread nè 🔍✨"
            )

            # Get user info for the name (use the person who mentioned @Jarvis)
            user_info = retry_api_call(lambda: app.client.users_info(user=user_id))
            user_name = user_info["user"]["real_name"] if user_info.get("user") else "Unknown"

            # Generate timesheet data - use the channel where @Jarvis was mentioned
            # and search for replies from the user who mentioned @Jarvis
            data_rows = generate_timesheet_data(
                client=app.client,
                channel_id=channel_id,
                user_id=user_id,  # Use the actual user who mentioned @Jarvis
                start_date=start_date,
                end_date=end_date,
                user_name=user_name
            )

            if not data_rows:
                say(
                    channel=user_id,
                    text="Hông tìm thấy dữ liệu gì hết á 🥲 (cuối tuần được nghỉ nên cục cưng bỏ qua nha~)"
                )
                return

            # Create CSV file
            filename, csv_content = create_timesheet_csv(data_rows, start_date, end_date)

            # Open DM conversation to get channel ID
            dm_response = retry_api_call(lambda: app.client.conversations_open(users=[user_id]))
            dm_channel_id = dm_response["channel"]["id"]

            # Upload CSV to Slack DM (use longer retry for file upload)
            retry_api_call(
                lambda: app.client.files_upload_v2(
                    channel=dm_channel_id,
                    file=csv_content,
                    filename=filename,
                    title=f"Timesheet {start_date.strftime('%Y/%m/%d')} to {end_date.strftime('%Y/%m/%d')}",
                    initial_comment=f"🎉 Xong rồi nè, timesheet của bạn đây~\n\n"
                                   f"📅 Từ ngày: {start_date.strftime('%d/%m/%Y')} đến {end_date.strftime('%d/%m/%Y')}\n"
                                   f"📝 Tổng cộng: {len(data_rows)} dòng ({len(data_rows) // 2} ngày)\n\n"
                                   f"Mở bằng Excel hoặc Google Sheets rồi copy-paste vào timesheet nha! 💕"
                ),
                max_retries=3,
                initial_delay=2  # Longer initial delay for file upload
            )

            # React to the original request message to indicate success
            add_reaction_safe(app.client, channel_id, message_ts)

        except Exception as e:
            print(f"Error generating timesheet: {e}")
            say(
                channel=user_id,
                text=f"Huhu, cục cưng bị lỗi rồi 😭\n\nLỗi: {e}"
            )

    # Keep the summary command for backwards compatibility
    elif "summary" in text.lower():
        say(
            channel=user_id,
            text="Lệnh summary không còn dùng nữa nha 🙈\n\n"
                 "Thử lệnh mới nè:\n"
                 "• `@Cục cưng timesheet 12/1 to 12/29`\n"
                 "• `@Cục cưng timesheet this week`\n"
                 "• `@Cục cưng timesheet last week`"
        )

    else:
        say(
            channel=user_id,
            text="Chào bạn~ 🌸 Cục cưng có thể giúp bạn tạo timesheet nè!\n\n"
                 "Thử một trong các lệnh này nha:\n"
                 "• `@Cục cưng timesheet 12/1 to 12/29`\n"
                 "• `@Cục cưng timesheet this week`\n"
                 "• `@Cục cưng timesheet last week`"
        )


# --- 6. Home Tab ---

@app.event("app_home_opened")
def handle_app_home_opened(client, event):
    """
    Display a welcome message when users open the Cục cưng Home tab.
    """
    user_id = event["user"]

    # Build the Home Tab view using Block Kit
    home_view = {
        "type": "home",
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🌸 Chào mừng đến với Cục cưng!",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Cục cưng là một bot nhỏ xinh giúp bạn tạo timesheet tự động từ các daily report thread~ 💕"
                }
            },
            {
                "type": "divider"
            },
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "📖 Hướng dẫn sử dụng",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Tạo timesheet theo khoảng ngày:*\n`@Cục cưng timesheet 12/1 to 12/29`\n`@Cục cưng timesheet 12/1 - 12/29`\n`@Cục cưng timesheet 12/1 ~ 12/29`"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Tạo timesheet nhanh:*\n`@Cục cưng timesheet this week` - Tuần này\n`@Cục cưng timesheet last week` - Tuần trước"
                }
            },
            {
                "type": "divider"
            },
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "✨ Cách hoạt động",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "1️⃣ Bạn mention Cục cưng trong channel có daily thread\n2️⃣ Cục cưng tìm các thread theo ngày (ví dụ: `12/25 (Thu)`)\n3️⃣ Cục cưng tìm reply của bạn trong thread đó\n4️⃣ Cục cưng lấy phần *Today:* và tạo CSV\n5️⃣ Gửi file CSV vào DM của bạn~ 🎉"
                }
            },
            {
                "type": "divider"
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "💡 *Tip:* Khi xong, Cục cưng sẽ react ✅ vào tin nhắn của bạn nha!"
                    }
                ]
            }
        ]
    }

    # Publish the Home Tab view
    try:
        client.views_publish(user_id=user_id, view=home_view)
    except Exception as e:
        print(f"Error publishing home tab: {e}")
