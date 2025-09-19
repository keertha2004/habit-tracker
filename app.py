"""
Personal Daily Habit Tracker - Single file Streamlit app (SQLite-backed)

Upgrades in this version:
 - UI polish: cards, nicer layout, quotes, emojis
 - Habit fields: Priority + Category
 - Streak logic fixed (uses `status` correctly)
 - Weekly summary + badges (gamification)
 - Analytics: category completion, leaderboard (Top/Bottom 3),
   monthly trend, contribution-style heatmap, improved KPIs
 - Safer DB init with light migrations for new columns

Run:
    pip install streamlit pandas plotly
    streamlit run app.py
"""

import os
import secrets
import hashlib
import sqlite3
from datetime import date, datetime, timedelta
import calendar
import pandas as pd
import plotly.express as px
import streamlit as st

# ---------------------------
# Config
# ---------------------------
DB_FILENAME = "habit_tracker.db"
DB_PATH = os.path.join(os.getcwd(), DB_FILENAME)


st.set_page_config(
    page_title="🌱 Habit Tracker",
    page_icon="✅",
    layout="wide"
)

# ---------------------------
# DB helpers (open/close per call to avoid locks)
# ---------------------------

def get_connection():
    # timeout lets SQLite wait for up to 10s if the DB is temporarily locked
    return sqlite3.connect(DB_PATH, timeout=10)


def _column_exists(conn, table: str, column: str) -> bool:
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    cols = [r[1] for r in cur.fetchall()]
    return column in cols


def init_db():
    with get_connection() as conn:
        cur = conn.cursor()
        # Base tables
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                age INTEGER,
                role TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS habits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                priority TEXT DEFAULT 'Medium',
                category TEXT DEFAULT 'Personal',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS habit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                habit_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                status INTEGER NOT NULL,
                UNIQUE(habit_id, date),
                FOREIGN KEY(habit_id) REFERENCES habits(id)
            )
        """
        )
        conn.commit()

        # Light migrations for existing DBs (add columns if missing)
        # Add priority/category to habits if old DB
        for col, default in [("priority", "'Medium'"), ("category", "'Personal'")]:
            if not _column_exists(conn, "habits", col):
                try:
                    cur.execute(f"ALTER TABLE habits ADD COLUMN {col} TEXT DEFAULT {default}")
                except Exception:
                    pass
        conn.commit()


init_db()

# ---------------------------
# Password helpers
# ---------------------------

def hash_password(password: str, salt: str | None = None):
    """Return (hash_hex, salt). If salt not provided create new random salt."""
    if salt is None:
        salt = secrets.token_hex(16)
    h = hashlib.sha256((password + salt).encode("utf-8")).hexdigest()
    return h, salt


def create_user(username: str, password: str, age: int, role: str):
    """Create a user. Return (True, msg)"""
    username = (username or "").strip()
    if not username or not password:
        return False, "Username and password required."
    pw_hash, salt = hash_password(password)
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO users (username, password_hash, salt, age, role) VALUES (?, ?, ?, ?, ?)",
                (username, pw_hash, salt, int(age), role),
            )
            conn.commit()
        return True, "Account created."
    except sqlite3.IntegrityError:
        return False, "That username is already taken."


def authenticate_user(username: str, password: str):
    """Return user dict or None"""
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, username, password_hash, salt, age, role FROM users WHERE username=?",
            (username.strip(),),
        )
        row = cur.fetchone()
    if not row:
        return None
    uid, uname, pw_hash, salt, age, role = row
    check_hash, _ = hash_password(password, salt)
    if check_hash == pw_hash:
        return {"id": uid, "username": uname, "age": age, "role": role}
    return None

# ---------------------------
# Habit & Log helpers
# ---------------------------

def add_habit(user_id: int, name: str, priority: str = "Medium", category: str = "Personal"):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO habits (user_id, name, priority, category) VALUES (?, ?, ?, ?)",
            (user_id, name.strip(), priority, category),
        )
        conn.commit()


def get_habits(user_id: int):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, name, priority, category FROM habits WHERE user_id=? ORDER BY id DESC",
            (user_id,),
        )
        return cur.fetchall()  # list of (id, name, priority, category)


def delete_habit(habit_id: int):
    """Simplified safe delete for a habit and its logs."""
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM habit_logs WHERE habit_id=?", (habit_id,))
        cur.execute("DELETE FROM habits WHERE id=?", (habit_id,))
        conn.commit()


def log_habit(habit_id: int, log_date: str, status: int):
    # Upsert: if exists update else insert
    with get_connection() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO habit_logs (habit_id, date, status) VALUES (?, ?, ?)",
                (habit_id, log_date, int(status)),
            )
        except sqlite3.IntegrityError:
            cur.execute(
                "UPDATE habit_logs SET status=? WHERE habit_id=? AND date=?",
                (int(status), habit_id, log_date),
            )
        conn.commit()


def get_log(habit_id: int, log_date: str):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT status FROM habit_logs WHERE habit_id=? AND date=?",
            (habit_id, log_date),
        )
        r = cur.fetchone()
        return int(r[0]) if r else 0

def ensure_daily_logs_for_date(user_id: int, log_date: str | None = None):
    """
    Ensure each habit for user_id has a log row for `log_date`.
    - Inserts status=0 (missed) for habits that don't already have a row.
    - Uses INSERT OR IGNORE so it is idempotent.
    """
    if log_date is None:
        log_date = date.today().isoformat()
    with get_connection() as conn:
        cur = conn.cursor()
        # get habit ids
        cur.execute("SELECT id FROM habits WHERE user_id=?", (user_id,))
        rows = cur.fetchall()
        for (hid,) in rows:
            cur.execute(
                "INSERT OR IGNORE INTO habit_logs (habit_id, date, status) VALUES (?, ?, ?)",
                (hid, log_date, 0),
            )
        conn.commit()


def get_logs_for_user(user_id: int) -> pd.DataFrame:
    query = """
        SELECT h.id AS habit_id, h.name AS habit_name, h.priority, h.category, l.date, l.status
        FROM habits h
        LEFT JOIN habit_logs l ON h.id = l.habit_id
        WHERE h.user_id = ?
        ORDER BY l.date
    """
    with get_connection() as conn:
        df = pd.read_sql_query(query, conn, params=(user_id,))
    return df


def delete_account(user_id: int):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM habit_logs WHERE habit_id IN (SELECT id FROM habits WHERE user_id=?)",
            (user_id,),
        )
        cur.execute("DELETE FROM habits WHERE user_id=?", (user_id,))
        cur.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()

# UI styling
# Custom Theme (colors + font)

def inject_css():
    st.markdown(
        """
        <style>
        /* ====== Global App Background ====== */
        .stApp {
            background-color: #f5eec2;
            font-family: 'Poppins', sans-serif;
        }

        /* ====== Headers ====== */
        h1, h2, h3, h4 , h5 , h6{
            font-family: 'Poppins', sans-serif;
            color: #416a59;
            text-align: center;
            font-weight: 700;
        }

        /* Subtitle text */
        .subtitle {
            color: #39395f;
            text-align: center;
            font-size: 1.2rem;
            margin-bottom: 1rem;
        }
        /* subheader*/
        

        /* ====== Sidebar Styling ====== */
        [data-testid="stSidebar"] > div:first-child {
            background: #416a59;
        }
        [data-testid="stSidebar"] * {
            color: #f5eec2 !important;
        }

        /* ====== Input Fields (Text, Number, Select) ====== */
        
        /* ====== Buttons ====== */
        .stButton > button {
            background-color: #416a59;
            color: white !important;
            border: none;
            border-radius: 8px;
            padding: 0.6em 1.2em;
            font-size: 1em;
            font-weight: 600;
            cursor: pointer;
            transition: 0.3s ease-in-out;
        }
        .stButton > button:hover {
            background-color: #f5eec2;
            color: #416a59 !important;
            transform: scale(1.05);
            border: 1px solid #416a59;
        }

        /* ====== Forms (like Add Habit) ====== */
        section[data-testid="stForm"] {
            background: beige !important;
            padding: 1.5em;
            border-radius: 12px;
            border: 2px solid #416a59;
        }
        section[data-testid="stForm"] label {
            color: #416a59 !important;
            font-weight: 600;
        }
        section[data-testid="stForm"] input, 
        section[data-testid="stForm"] select {
            background-color: #DED1B4 !important;
            color: #416a59 !important;
            border: 1px solid #416a59 !important;
            border-radius: 6px !important;
        }
        section[data-testid="stForm"] button {
            background-color: #416a59 !important;
            color: white !important;
        }
        section[data-testid="stForm"] button:hover {
            background-color: #f5eec2 !important;
            color: #416a59 !important;
        }

        /* ====== Alerts (Info/Success/Warning/Error) ====== */
        .stAlert {
            border-radius: 12px !important;
            font-weight: 500 !important;
        }

        /* ====== KPI Cards ====== */
        .kpi {
            background: white;
            border: 2px solid #416a59;
            border-radius: 12px;
            padding: 1em;
            text-align: center;
            color: #39395f;
            font-weight: bold;
            box-shadow: 2px 2px 8px rgba(65,106,89,0.1);
        }
        .kpi .muted {
            font-size: 0.9em;
            color: #416a59;
            margin-bottom: 0.3em;
        }

        /* ====== Badges ====== */
        .badge {
            background: #416a59;
            color: white;
            padding: 0.3em 0.8em;
            border-radius: 20px;
            font-size: 0.9em;
            margin-right: 0.4em;
        }
        
        </style>
        """,
        unsafe_allow_html=True
    )


inject_css()

# Utilities

def quote_of_the_day():
    quotes = [
        "Small steps every day lead to big results.",
        "Your future is built by what you do today.",
        "Consistency beats intensity.",
        "One day or day one — you decide.",
        "Wins are wins, even if tiny.",
    ]
    i = date.today().toordinal() % len(quotes)
    return quotes[i]


def compute_today_progress(habits_rows, user_id):
    today = date.today().isoformat()
    total = len(habits_rows)
    done = 0
    for hid, _name, _p, _c in habits_rows:
        if get_log(hid, today):
            done += 1
    pct = int(round((done / total) * 100)) if total else 0
    return done, total, pct

# Session handling

if "user" not in st.session_state:
    st.session_state.user = None

# Sidebar navigation
# Initialize navigation state
if "nav" not in st.session_state:
    st.session_state.nav = "Home"

# Sidebar
st.sidebar.markdown("## Navigation")
st.session_state.nav = st.sidebar.radio(
    "",
    ["Home", "Register", "Login", "Habit Tracker", "Analytics", "Profile", "Logout"],
    index=["Home", "Register", "Login", "Habit Tracker", "Analytics", "Profile", "Logout"].index(st.session_state.nav)
)

# Use nav everywhere
nav = st.session_state.nav
# ---- Home ----
if nav == "Home":
    # Hero Section
    st.markdown("""
    <div style="text-align:center; padding:2rem; background-color:#f5eec2; border-radius:20px; box-shadow: 0px 4px 15px rgba(0,0,0,0.2);">
        <h1 style="color:#416a59; font-size:3rem;"> Welcome to Habit Tracker</h1>
        <p style="color:#416a59; font-size:1.3rem;">Track. Improve. Grow. Make each day count!</p>
    </div>
    """, unsafe_allow_html=True)
    st.markdown("<br>", unsafe_allow_html=True)

    # CTA Buttons
    col1, col2 , col3,col4 ,col5,col6= st.columns(6)
    with col3:
        if st.button("📝 Register ", key="register"):
            st.session_state.nav = "Register"
            st.rerun()
    with col4:
        if st.button("🔑 Login", key="Login"):
            st.session_state.nav = "Login"
            st.rerun()

    st.markdown("<br>", unsafe_allow_html=True)

    # Features Section
    st.markdown("""<div style="text-align:center;"><p style="font-size:3rem; color:#416a59; font-weight:bold;">Why use Habit Tracker?</p></div> """,unsafe_allow_html=True)
    features = [
        "📅 Daily Habit Logging",
        "📈 Visual Analytics & Charts",
        "🏆 Streaks & Gamification",
        "💡 Suggested Habits & Tips",
        "📥 Export Logs for deeper analysis"
    ]
    cols = st.columns(len(features))
    for i, f in enumerate(features):
        with cols[i]:
            st.markdown(f"""
            <div style="
                background:#416a59; 
                color:#f5eec2; 
                padding:1rem; 
                border-radius:15px; 
                text-align:center; 
                font-weight:bold;
                box-shadow: 0px 4px 10px rgba(0,0,0,0.1);
                ">
                {f}
            </div>
            """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    # Motivational Quote
    st.markdown(f"""
    <div style="text-align:center; font-size:1.2rem; font-style:italic; margin-top:2rem; color:#416a59;">
        💬 "{quote_of_the_day()}"
    </div>
    """, unsafe_allow_html=True)
    
    st.markdown("---")

# ---- Register ----
elif nav == "Register":
    st.markdown("""<div style="text-align:center;"><p style="font-size:3rem; color:#416a59; font-weight:bold;">Create an Account</p></div> """,unsafe_allow_html=True)
    with st.form("register_form"):
        ru = st.text_input("Choose a username")
        ra = st.number_input("Age", min_value=8, max_value=120, value=20)
        rrole = st.selectbox("Role", ["Student", "Professional", "Retired"])
        rp1 = st.text_input("Password", type="password")
        rp2 = st.text_input("Confirm password", type="password")
        submitted = st.form_submit_button("Create account")
        if submitted:
            if rp1 != rp2:
                st.warning("Passwords don't match.")
            else:
                ok, msg = create_user(ru, rp1, ra, rrole)
                if ok:
                    st.success(msg + " — now login from below.")
                else:
                    st.error(msg)
    
    # Inline switch to login
    st.markdown(
        '',unsafe_allow_html=True
    )
    if st.button(" Already have an account? Login here", key="login_here" ):
        st.session_state.nav = "Login"
        st.rerun()

# ---- Login ----
elif nav == "Login":
    st.markdown("""<div style="text-align:center;"><p style="font-size:3rem; color:#416a59; font-weight:bold;">Sign in</p></div> """,unsafe_allow_html=True)
    with st.form("login_form"):
        lu = st.text_input("Username")
        lp = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")

    if submitted:
        user = authenticate_user(lu, lp)
        if user:
            st.session_state.user = user
            st.session_state.login_success = True
            st.session_state.nav = "Habit Tracker"
            st.rerun()
        else:
            st.session_state.login_success = False
            st.error("❌ Invalid credentials. Please try again.")

    if st.session_state.get("login_success") and st.session_state.get("user"):
        st.success(f"✅ Logged in as {st.session_state.user['username']}")
        st.info("You can now add habits and track your progress in the Habit Tracker tab.")

    st.markdown(
        '',
        unsafe_allow_html=True
    )
    if st.button("Don’t have an account? Create here", key="create_account_here"):
        st.session_state.nav = "Register"
        st.rerun()

# ---- Habit Tracker ----
elif nav == "Habit Tracker":
    if not st.session_state.user:
        st.warning("🔐 Please login first.")
        st.stop()

    user = st.session_state.user  

    # ensure we have a log row for *every* habit for today (so missed/completed is recorded)
    ensure_daily_logs_for_date(user["id"], date.today().isoformat())

    habits = get_habits(user["id"])  # (id, name, priority, category)


    st.markdown(
    """
    <div style="text-align:center;">
        <p style="font-size:3rem; color:#416a59; font-weight:bold;"> HABIT TRACKER</p>
    </div>
    """,
    unsafe_allow_html=True
)

    
    # Quote card
    with st.container():
            st.markdown(f"<div class='card' style='text-align:center'>👤 {user['username']} | 🎂 Age: {user['age']} | 💼 Role: {user['role']}</div>", unsafe_allow_html=True)
            st.markdown(f"""
    <div style="text-align:center; font-style:italic; margin-top:2rem; color:#416a59;">
         "{quote_of_the_day()}"
    </div>
    """, unsafe_allow_html=True)
            st.markdown(" ")

    # --- Add Habit --- (with Priority + Category)
    with st.container():
        with st.form("add_habit_form"):
            col1, col2, col3 = st.columns([5,2,2])
            with col1:
                new_habit = st.text_input("Name", placeholder="e.g., Morning walk, Read 20 min")
            with col2:
                priority = st.selectbox("Priority", ["High", "Medium", "Low"], index=1)
            with col3:
                category = st.selectbox("Category", ["Health", "Learning", "Work", "Personal"], index=0)
            submitted = st.form_submit_button(" Add Habit")
            if submitted:
                if new_habit.strip():
                    add_habit(user["id"], new_habit.strip(), priority, category)
                    st.success(f" Habit '{new_habit.strip()}' added.")
                    st.rerun()
                else:
                    st.warning("⚠️ Please enter a habit name.")

    # --- Suggestions ---
    st.markdown("""<div style="text-align:center;"><p style="font-size:2rem; color:#416a59; font-weight:bold;">Suggested habits for you</p></div> """,unsafe_allow_html=True)
    st.markdown(" ")
    age = user.get("age", 0) or 0
    role = user.get("role", "Student")

    if role == "Student" or (8 <= age <= 25):
        suggestions = ["📖 Study 2 hours", "🏃 Exercise 30 min", "📚 Read 20 min", "😴 Sleep 7-8 hours"]
    elif role == "Professional" or (25 < age <= 60):
        suggestions = ["🌅 Morning walk", "📵 No screens before bed", "📚 Read 20 min", "💪 Short workout"]
    else:
        suggestions = ["🚶 Morning walk", "🧘 Meditation 10 min", "👨‍👩‍👧 Connect with family", "🤸 Light stretching"]

    cols = st.columns(len(suggestions))
    for idx, s in enumerate(suggestions):
        with cols[idx]:
            if st.button(f"➕ {s}", key=f"sugg_{idx}"):
                add_habit(user["id"], s, "Medium", "Personal")
                st.success(f"Added: {s}")
                st.rerun()

    st.markdown("---")

    # --- Today's Habits ---
    st.markdown("""<div style="text-align:center;"><p style="font-size:2rem; color:#416a59; font-weight:bold;">Today's Habits</p></div> """,unsafe_allow_html=True)
    habits = get_habits(user["id"])  # (id, name, priority, category)
    today = date.today().isoformat()

    if not habits:
        st.info("🙃 No habits yet — add one above.")
    else:
        done_count, total, pct_today = compute_today_progress(habits, user["id"])
        k1, k2, k3 = st.columns(3)
        with k1:
            st.markdown(f"<div class='kpi'><div class='muted'>Today</div><h2>{done_count}/{total} done</h2></div>", unsafe_allow_html=True)
        with k2:
            st.markdown(f"<div class='kpi'><div class='muted'>Progress</div><h2>{pct_today}%</h2></div>", unsafe_allow_html=True)
        with k3:
            # Seven-day summary
            last7 = [date.today() - timedelta(days=i) for i in range(6, -1, -1)]
            # Compute average completion per day then average
            daily_pcts = []
            for d in last7:
                day_done = 0
                for hid, _n, _p, _c in habits:
                    day_done += 1 if get_log(hid, d.isoformat()) else 0
                day_pct = (day_done / total) * 100 if total else 0
                daily_pcts.append(day_pct)
            week_avg = int(round(sum(daily_pcts) / len(daily_pcts))) if daily_pcts else 0
            st.markdown(f"<div class='kpi'><div class='muted'>Last 7 days</div><h2>{week_avg}% avg</h2></div>", unsafe_allow_html=True)

        st.progress(pct_today / 100)

        for hid, hname, hprio, hcat in habits:
            col_h1, col_h2, col_h3, col_h4, col_h5 = st.columns([3,2,2,2,1])

            st.markdown("   ")

            # Habit name + meta
            with col_h1:
                st.markdown(f"**{hname}**  ")
                st.caption(f"Priority: {hprio} • Category: {hcat}")

            # Checkbox for today
            with col_h2:
                init_status = bool(get_log(hid, today))
                checked = st.checkbox("Done", value=init_status, key=f"chk_{hid}_{today}")
                if checked != init_status:
                    log_habit(hid, today, 1 if checked else 0)
                    st.rerun()

            # Streak counter (fixed to use status)
            with col_h3:
                logs_df = get_logs_for_user(user["id"])  # includes status
                if not logs_df.empty:
                    habit_logs = (
                        logs_df[logs_df["habit_id"] == hid]
                        .dropna(subset=["date"])
                        .sort_values("date", ascending=False)
                    )
                    # Robust date parsing for habit logs
                    habit_logs["date"] = pd.to_datetime(habit_logs["date"], errors="coerce").dt.date
                    habit_logs = habit_logs.dropna(subset=["date"])
                    done_dates = set(habit_logs.loc[habit_logs["status"] == 1, "date"].tolist())

                    streak = 0
                    check_day = date.today()
                    while check_day in done_dates:
                        streak += 1
                        check_day -= timedelta(days=1)
                else:
                    streak = 0
                st.write(f"🔥 {streak} days")

            # Quick log yesterday toggle
            with col_h4:
                yday = (date.today() - timedelta(days=1)).isoformat()
                was_done = bool(get_log(hid, yday))
                if st.button("Mark yesterday", key=f"y_{hid}"):
                    log_habit(hid, yday, 1 if not was_done else 0)
                    st.rerun()

            # Delete button
            with col_h5:
                if st.button("🗑️", key=f"del_{hid}"):
                    delete_habit(hid)
                    st.rerun()

        # Badges
        logs_df = get_logs_for_user(user["id"]).copy()
        if not logs_df.empty:
            total_logs = int((logs_df["status"] == 1).sum())
            # any 7-day streak?
            badges = []
            # compute max streak per habit quickly
            for hid in logs_df["habit_id"].dropna().unique():
                sub = logs_df[logs_df["habit_id"] == hid].dropna(subset=["date"]).copy()
                sub["date"] = pd.to_datetime(sub["date"]).dt.date
                done_dates = set(sub[sub["status"] == 1]["date"].tolist())
                streak = 0
                check = date.today()
                while check in done_dates:
                    streak += 1
                    check -= timedelta(days=1)
                if streak >= 7:
                    badges.append("🏆 7-day streak")
                    break
            if total_logs >= 100:
                badges.append("💯 100 logs")
            # 30-day consistency
            last30 = pd.Timestamp.today().normalize() - pd.Timedelta(days=30)
            sub30 = logs_df[pd.to_datetime(logs_df["date"]) >= last30]

            if not sub30.empty:
                daily = sub30.groupby(pd.to_datetime(sub30["date"]).dt.date)["status"].mean()
                if daily.mean() >= 0.7:
                    badges.append("🟢 30-day 70%+")
            if badges:
                st.markdown("**Badges:** " + " ".join([f"<span class='badge'>{b}</span>" for b in badges]), unsafe_allow_html=True)

    st.markdown("---")

    # --- Logs & Export ---
    logs_df = get_logs_for_user(user["id"])
    if not logs_df.empty:
        with st.expander("📄 View Detailed Logs"):
            disp = logs_df.copy()
            disp["date"] = pd.to_datetime(disp["date"], errors="coerce")
            disp = disp.dropna(subset=["date"])
            # human readable status column
            disp["status_label"] = disp["status"].map({1: "✅ Completed", 0: "❌ Missed"})
            disp = disp[["habit_name", "date", "status_label", "priority", "category"]].rename(
                columns={"habit_name": "Habit", "date": "Date", "status_label": "Status", "priority": "Priority", "category": "Category"}
            )
            st.dataframe(disp.sort_values(["Date", "Habit"], ascending=[False, True]), use_container_width=True)

            csv = disp.to_csv(index=False)
            st.download_button(
                "⬇️ Download my logs (CSV)", data=csv, file_name="habit_logs.csv", mime="text/csv"
            )
    else:
        st.info("No logs yet. Complete some habits to build your history.")

    st.info("📈 Want deeper insights? Open the **Analytics Dashboard** from the sidebar.")

# ---- Analytics ----
elif nav == "Analytics":
    if not st.session_state.user:
        st.warning("🔐 Please login first.")
        st.stop()

    user = st.session_state.user
    st.markdown(
        """<div style="text-align:center;">
            <p style="font-size:3rem; color:#416a59; font-weight:bold;">ANALYTICS DASHBOARD</p>
        </div>""",
        unsafe_allow_html=True
    )

    with st.container():
        st.markdown(
            f"<div class='card' style='text-align:center'>👤 {user['username']} | 🎂 Age: {user['age']} | 💼 Role: {user['role']}</div>",
            unsafe_allow_html=True
        )
        st.markdown(
            f"""
            <div style="text-align:center; font-style:italic; margin-top:2rem; color:#416a59;">
                 "{quote_of_the_day()}"
            </div>
            """,
            unsafe_allow_html=True
        )


    # ---------------------------
    # Load + prepare data
    # ---------------------------
    df = get_logs_for_user(user["id"]).copy()
    # require at least one row with a date & status
    if df.empty or df[["date", "status"]].dropna().empty:
        st.info("No logs yet. Mark some habits as done on the Habit Tracker page.")
        st.stop()

    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"]).copy()
    df["status"] = df["status"].fillna(0).astype(int)

    # ---------------------------
    # Filters (date range, category, habits)
    # ---------------------------
    with st.expander("🔎 Filters", expanded=True):
        # Date range (use date_input for clarity)
        min_d, max_d = df["date"].min().date(), df["date"].max().date()
        start_date, end_date = st.date_input(
            "Date range",
            value=(max(min_d, max_d - timedelta(days=29)), max_d),
            min_value=min_d,
            max_value=max_d
        )

        # Category filter
        all_categories = sorted([c for c in df["category"].dropna().unique()])
        sel_categories = st.multiselect(
            "Categories",
            options=all_categories,
            default=all_categories if all_categories else []
        )

        # Habit filter (optional)
        all_habits = sorted(df["habit_name"].dropna().unique())
        sel_habits = st.multiselect(
            "Habits",
            options=all_habits,
            default=all_habits[:10] if len(all_habits) > 10 else all_habits,
            help="Tip: Limit selection if you have many habits."
        )

    # Apply filters safely
    mask = (df["date"].dt.date >= start_date) & (df["date"].dt.date <= end_date)
    if sel_categories:
        mask &= df["category"].isin(sel_categories)
    if sel_habits:
        mask &= df["habit_name"].isin(sel_habits)
    fdf = df.loc[mask].copy()

    if fdf.empty:
        st.info("No data for the chosen filters.")
        st.stop()

    # Use total number of active habits for user as denominator (safer)
    habits_list = get_habits(user["id"])
    total_habits_user = len(habits_list)
    if total_habits_user == 0:
       st.info("No habits for this user yet.")
       st.stop()

    # Number of days in the selected range (used as denominator for per-habit %)
    days_count = (end_date - start_date).days + 1

    # ---------------------------
    # KPI Cards
    # ---------------------------
    total_habits = fdf["habit_name"].nunique()
    total_completions = int((fdf["status"] == 1).sum())

    # Avg daily completion: calculate per-day completed / total_habits_user then average
    date_range = pd.date_range(start_date, end_date)
    daily_percent_list = []
    for d in date_range:
        dcount = int(fdf.loc[fdf["date"].dt.date == d.date(), "status"].sum())
        daily_percent_list.append((dcount / total_habits_user) * 100)
    avg_daily_completion = round(sum(daily_percent_list) / len(daily_percent_list), 1) if daily_percent_list else 0.0
    

    # streak helpers
    def max_streak_for_dates(done_dates_set):
        if not done_dates_set:
            return 0
        longest = 0
        days = sorted(done_dates_set)
        days_set = set(days)
        for d in days:
            if (d - timedelta(days=1)) not in days_set:  # start of streak
                length = 1
                nxt = d + timedelta(days=1)
                while nxt in days_set:
                    length += 1
                    nxt += timedelta(days=1)
                longest = max(longest, length)
        return longest

    def current_streak_for_dates(done_dates_set):
        cur = 0
        check = date.today()
        while check in done_dates_set:
            cur += 1
            check -= timedelta(days=1)
        return cur

    best_longest_streak = 0
    best_current_streak = 0
    for hid in fdf["habit_id"].dropna().unique():
        sub = fdf[fdf["habit_id"] == hid].copy()
        sub["date"] = pd.to_datetime(sub["date"]).dt.date
        done_dates = set(sub.loc[sub["status"] == 1, "date"].tolist())
        if done_dates:
            best_longest_streak = max(best_longest_streak, max_streak_for_dates(done_dates))
            best_current_streak = max(best_current_streak, current_streak_for_dates(done_dates))

    st.markdown(
        f"""
        <div style="display:flex; flex-wrap:wrap; gap:1.2rem; margin:2rem 0;">
            <div class="kpi" style="flex:1; min-width:200px;">
                <div class="muted">Total Habits (in view)</div>
                <h2>{total_habits}</h2>
            </div>
            <div class="kpi" style="flex:1; min-width:200px;">
                <div class="muted">Total Completions</div>
                <h2>{total_completions}</h2>
            </div>
            <div class="kpi" style="flex:1; min-width:200px;">
                <div class="muted">Avg Daily Completion</div>
                <h2>{avg_daily_completion}%</h2>
            </div>
            <div class="kpi" style="flex:1; min-width:200px;">
                <div class="muted">Best Current Streak</div>
                <h2>{best_current_streak} 🔥</h2>
            </div>
            <div class="kpi" style="flex:1; min-width:200px;">
                <div class="muted">Best Longest Streak</div>
                <h2>{best_longest_streak} 🏆</h2>
            </div>
        </div>
        """,
        unsafe_allow_html=True
    )

    st.markdown("---")

    # ---------------------------
    # Charts Row 1: Completion per Habit + Category Completion
    # ---------------------------
    col1, col2 = st.columns(2)

    # For per-habit percent we use: completed_count_in_range / days_count * 100
    with col1:
        st.subheader(" Completion Rate per Habit")
        completed_by_habit = fdf.loc[fdf["status"] == 1].groupby("habit_name")["status"].count()
        # Ensure every selected habit appears
        habit_names = sorted(set(fdf["habit_name"].dropna().unique()))
        comp_rows = []
        for h in habit_names:
            completed = int(completed_by_habit.get(h, 0))
            percent = round((completed / days_count) * 100, 1) if days_count > 0 else 0.0
            comp_rows.append({"Habit": h, "Percent": percent})

        comp_plot = pd.DataFrame(comp_rows).sort_values("Percent", ascending=False)
        if comp_plot.empty:
            st.info("No completion data found.")
        else:
            fig = px.bar(
                comp_plot,
                x="Habit",
                y="Percent",
                text="Percent",
                labels={"Habit": "Habit", "Percent": "% Completed"},
                color="Percent",
                color_continuous_scale=["#416a59", "beige"],
                title="Completion % by Habit (over selected range)"
            )
            fig.update_traces(textposition="outside", marker_line_color="white", marker_line_width=1.0)
            fig.update_layout(
                plot_bgcolor="white",
                paper_bgcolor="white",
                font=dict(color="#416a59"),
                height=420, margin=dict(l=20, r=20, t=50, b=60), xaxis_tickangle=-20
            )
            st.plotly_chart(fig, use_container_width=True)

    with col2:
        st.subheader(" Completion by Category")
        # compute per-category percent: total completions in category / (days_count * #habits_in_category)
        habits_df = pd.DataFrame(habits_list, columns=["id", "name", "priority", "category"])
        if "category" in fdf.columns and not fdf["category"].dropna().empty:
            # Count number of active habits per category (based on current habits list)
            cat_counts = habits_df.groupby("category")["name"].nunique().to_dict()
            comp_cat = fdf.loc[fdf["status"] == 1].groupby("category")["status"].count().to_dict()
            cat_rows = []
            for cat_name, habit_count in cat_counts.items():
                completed = int(comp_cat.get(cat_name, 0))
                denom = max(1, habit_count * days_count)
                percent = round((completed / denom) * 100, 1)
                cat_rows.append({"Category": cat_name, "Percent": percent})
            cat_df = pd.DataFrame(cat_rows).sort_values("Percent", ascending=False)
            if cat_df.empty:
                st.info("No category data yet.")
            else:
                figc = px.pie(
                    cat_df,
                    names="Category",
                    values="Percent",
                    color="Category",
                    color_discrete_sequence=["#416a59", "#b5c99a", "beige", "#b2ddb2"],
                    title="Completion % by Category (adjusted)"
                )
                figc.update_traces(textinfo="percent+label", pull=[0.05]*len(cat_df))
                figc.update_layout(
                    plot_bgcolor="white",
                    paper_bgcolor="white",
                    font=dict(color="#416a59"),
                    height=420, margin=dict(l=20, r=20, t=50, b=20)
                )
                st.plotly_chart(figc, use_container_width=True)
        else:
            st.info("Categories not available in your data.")

    st.markdown("---")

    # ---------------------------
    # Charts Row 2: Weekly Trend (last 7 days in filter) + Leaderboard
    # ---------------------------
    col1, col2 = st.columns(2)

    with col1:
        st.subheader(" Weekly Trend (last 7 days within selection)")
        # Compute the last 7 days relative to the selected end date
        end_dt = pd.to_datetime(end_date)
        start_7 = end_dt - pd.Timedelta(days=6)
        # clamp to start_date
        start_7 = max(pd.to_datetime(start_date), start_7)
        all_days = pd.date_range(start_7.date(), end_dt.date())
        daily_rows = []
        for d in all_days:
            c = int(fdf.loc[fdf["date"].dt.date == d.date(), "status"].sum())
            pct = round((c / total_habits_user) * 100, 1) if total_habits_user > 0 else 0.0
            daily_rows.append({"Date": d, "Percent": pct, "Completed": c})
        daily = pd.DataFrame(daily_rows)
        if daily.empty:
            st.info("No activity in the last 7 days of the selected range.")
        else:
            fig2 = px.line(
                daily,
                x="Date",
                y="Percent",
                markers=True,
                labels={"Date": "Date", "Percent": "% Completed"},
                title="Daily completion % (last 7 days)",
                line_shape="spline",
                color_discrete_sequence=["#416a59"]
            )
            fig2.update_yaxes(range=[0, 100])
            fig2.update_layout(
                plot_bgcolor="white",
                paper_bgcolor="white",
                font=dict(color="#416a59"),
                height=420, margin=dict(l=20, r=20, t=50, b=40)
            )
            st.plotly_chart(fig2, use_container_width=True)

    with col2:
        st.subheader(" Leaderboard")
        # Compute percent per habit over selected range using days_count
        completed_by_habit = fdf.loc[fdf["status"] == 1].groupby("habit_name")["status"].count()
        lb_rows = []
        for h in sorted(set(fdf["habit_name"].dropna().unique())):
            completed = int(completed_by_habit.get(h, 0))
            percent = round((completed / days_count) * 100, 1) if days_count > 0 else 0.0
            lb_rows.append({"habit_name": h, "percent": percent})
        lb = pd.DataFrame(lb_rows).sort_values("percent", ascending=False)
        if lb.empty:
            st.info("Not enough data yet.")
        else:
            top3 = lb.head(3).rename(columns={"habit_name": "Habit", "percent": "% Done"})
            bottom3 = lb.tail(3).rename(columns={"habit_name": "Habit", "percent": "% Done"})
            st.write("**Top 3**")
            st.dataframe(top3.set_index("Habit"), use_container_width=True)
            st.write("**Needs Attention (Bottom 3)**")
            st.dataframe(bottom3.set_index("Habit"), use_container_width=True)

    st.markdown("---")

    # ---------------------------
    # Charts Row 3: Monthly Trend + Contribution Heatmap (last 90 days in selection)
    # ---------------------------
    col1, col2 = st.columns(2)

    with col1:
        st.subheader(" Monthly Trend")
        # Build daily percent for entire selected range, then group by month
        all_calendar = pd.date_range(start_date, end_date)
        calendar_rows = []
        for d in all_calendar:
            c = int(fdf.loc[fdf["date"].dt.date == d.date(), "status"].sum())
            pct = (c / total_habits_user) * 100 if total_habits_user > 0 else 0.0
            calendar_rows.append({"day": d, "Percent": pct})
        calendar_df = pd.DataFrame(calendar_rows)
        if calendar_df.empty:
            st.info("No monthly data yet.")
        else:
            calendar_df["month"] = calendar_df["day"].dt.to_period("M").dt.to_timestamp()
            monthly = calendar_df.groupby("month", as_index=False)["Percent"].mean().round(1)
            if monthly.empty:
                st.info("No monthly data yet.")
            else:
                monthly_plot = monthly.rename(columns={"month": "Month", "Percent": "Percent"})
                figm = px.bar(
                    monthly_plot,
                    x="Month",
                    y="Percent",
                    text="Percent",
                    labels={"Month": "Month", "Percent": "% Completed"},
                    color="Percent",
                    color_continuous_scale=["white", "#416a59"],
                    title="Completion % by Month"
                )
                figm.update_traces(textposition="outside")
                figm.update_layout(
                    plot_bgcolor="white",
                    paper_bgcolor="white",
                    font=dict(color="#416a59"),
                    height=420, margin=dict(l=20, r=20, t=50, b=40)
                )
                st.plotly_chart(figm, use_container_width=True)

    with col2:
        st.subheader(" Contribution Heatmap (last 90 days in selection)")
        # Use the last up-to-90-day window inside the selected range
        cutoff = pd.to_datetime(end_date) - pd.Timedelta(days=89)
        heat_start = max(pd.to_datetime(start_date), cutoff)
        heat_days = pd.date_range(heat_start, pd.to_datetime(end_date))
        heat_rows = []
        for d in heat_days:
            completed = int(fdf.loc[fdf["date"].dt.date == d.date(), "status"].sum())
            pct = (completed / total_habits_user) if total_habits_user > 0 else 0.0
            heat_rows.append({"day": d.date(), "pct": pct})
        if not heat_rows:
            st.info("No recent activity in the last 90 days for the selected range.")
        else:
            heat_df = pd.DataFrame(heat_rows)
            heat_df["weekday"] = pd.to_datetime(heat_df["day"]).dt.weekday
            start_day = pd.to_datetime(heat_df["day"]).min()
            heat_df["week"] = ((pd.to_datetime(heat_df["day"]) - start_day).dt.days // 7).astype(int)
            pivot = heat_df.pivot(index="weekday", columns="week", values="pct").fillna(0)
            pivot = pivot.reindex(index=range(0, 7), fill_value=0)
            pivot.index = [calendar.day_abbr[i] for i in pivot.index]

            figh = px.imshow(
                pivot,
                aspect="auto",
                title="Daily completion (0–1) — darker = better",
                labels=dict(color="Completion"),
                color_continuous_scale=["#b5c99a", "#9baf81", "#416a59"]
            )
            figh.update_layout(
                plot_bgcolor="white",
                paper_bgcolor="white",
                font=dict(color="#416a59"),
                height=420, margin=dict(l=20, r=20, t=50, b=40)
            )
            st.plotly_chart(figh, use_container_width=True)

    st.markdown("---")
    st.info("📥 Tip: Download your logs from the Habit Tracker page for deeper analysis in Excel/Power BI.")

# ---- Profile ----
elif nav == "Profile":
    if not st.session_state.user:
        st.warning("Please login first.")
        st.stop()
    user = st.session_state.user
    st.markdown("""<div style="text-align:center;"><p style="font-size:3rem; color:#416a59; font-weight:bold;">Profile</p></div> """,unsafe_allow_html=True)
    st.write(f"**Username:** {user['username']}")
    st.write(f"**Age:** {user['age']}")
    st.write(f"**Role:** {user['role']}")
    if st.button("Delete my account (this will remove habits & logs)"):
        delete_account(user["id"])
        st.session_state.user = None
        st.success("Account deleted. You are signed out.")
        st.rerun()

# ---- Logout ----
elif nav == "Logout":
    st.markdown("""<div style="text-align:center;"><p style="font-size:3rem; color:#416a59; font-weight:bold;">Logout/p></div> """,unsafe_allow_html=True)
    st.write("Are you sure you want to log out?")

    if st.session_state.user:
        if st.button("Confirm Logout"):
            st.session_state.user = None
            st.success(" Logged out successfully!")
            st.rerun()
    else:
        st.info("You are not logged in! Please login first.")
