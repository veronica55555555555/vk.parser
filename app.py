import streamlit as st
import requests
import pandas as pd
from datetime import datetime, timezone
import io
from concurrent.futures import ThreadPoolExecutor, as_completed
import time

BASE_URL = "https://api.vk.com/method/"
API_VERSION = "5.131"

MAX_RETRIES = 3
RETRY_DELAY = 1  # секунд между попытками

# ---------- VK API helpers ----------

def vk_request(method, params, retries=MAX_RETRIES, delay=RETRY_DELAY, log_func=None):
    """
    Делает запрос к VK API с повторными попытками при ошибках.
    Ошибки VK не ломают весь парсер, выводятся в лог Streamlit.
    """
    for attempt in range(retries):
        try:
            r = requests.get(f"{BASE_URL}{method}", params=params, timeout=10).json()
            if "response" in r:
                return r["response"]
            elif "error" in r:
                error_info = r["error"]
                if log_func:
                    log_func(f"VK API Error ({method}): {error_info}")
                # Temporary errors: too many requests, internal server, rate limit
                if error_info.get("error_code") in [6, 10, 29] and attempt < retries - 1:
                    time.sleep(delay)
                    continue
                # Остальные ошибки прекращают выполнение
                return None
        except requests.exceptions.RequestException as e:
            if log_func:
                log_func(f"Network error ({method}): {e}")
            if attempt < retries - 1:
                time.sleep(delay)
                continue
            return None
    return None

def get_group_id(domain, token, log_func=None):
    params = {"access_token": token, "v": API_VERSION, "group_id": domain}
    response = vk_request("groups.getById", params, log_func=log_func)
    if response:
        return response[0]["id"]
    if log_func:
        log_func(f"❌ Не удалось получить ID группы для '{domain}'. Проверьте токен и domain.")
    return None

def get_all_posts(owner_id, token, batch_size=100, max_posts=None, log_func=None):
    posts = []
    offset = 0
    while True:
        params = {
            "access_token": token,
            "v": API_VERSION,
            "owner_id": owner_id,
            "count": batch_size,
            "offset": offset
        }
        response = vk_request("wall.get", params, log_func=log_func)
        if not response:
            break
        items = response.get("items", [])
        if not items:
            break
        posts.extend(items)
        offset += batch_size
        if max_posts and len(posts) >= max_posts:
            return posts[:max_posts]
    return posts

def get_comments(owner_id, post_id, token, date_from=None, date_to=None, log_func=None):
    comments = []
    offset = 0
    count = 100
    while True:
        params = {
            "access_token": token,
            "v": API_VERSION,
            "owner_id": owner_id,
            "post_id": post_id,
            "count": count,
            "offset": offset,
            "need_likes": 1,
            "preview_length": 0,
            "extended": 1
        }
        response = vk_request("wall.getComments", params, log_func=log_func)
        if not response:
            break
        items = response.get("items", [])
        if not items:
            break

        for c in items:
            comment_date = datetime.fromtimestamp(c["date"], tz=timezone.utc)
            if date_from and comment_date < date_from:
                continue
            if date_to and comment_date > date_to:
                continue

            comments.append({
                "comment_id": c.get("id"),
                "post_id": post_id,
                "post_url": f"https://vk.com/wall{owner_id}_{post_id}",
                "author_id": c.get("from_id"),
                "text": c.get("text", ""),
                "date": comment_date,
                "likes": c.get("likes", {}).get("count", 0),
                "thread_level": 0
            })

            if c.get("thread", {}).get("count", 0) > 0:
                for reply in c["thread"].get("items", []):
                    reply_date = datetime.fromtimestamp(reply["date"], tz=timezone.utc)
                    if date_from and reply_date < date_from:
                        continue
                    if date_to and reply_date > date_to:
                        continue
                    comments.append({
                        "comment_id": reply.get("id"),
                        "post_id": post_id,
                        "post_url": f"https://vk.com/wall{owner_id}_{post_id}",
                        "author_id": reply.get("from_id"),
                        "text": reply.get("text", ""),
                        "date": reply_date,
                        "likes": reply.get("likes", {}).get("count", 0),
                        "thread_level": 1
                    })

        offset += count
    return comments

def fetch_comments_parallel(owner_id, posts, token, max_comments=None, date_from=None, date_to=None, log_func=None):
    all_comments = []
    total_posts = len(posts)
    with ThreadPoolExecutor(max_workers=8) as executor:
        future_to_post = {
            executor.submit(get_comments, owner_id, post["id"], token, date_from, date_to, log_func): post
            for post in posts
        }

        for i, future in enumerate(as_completed(future_to_post), 1):
            post = future_to_post[future]
            post_id = post["id"]
            try:
                comments = future.result()
            except Exception as e:
                if log_func:
                    log_func(f"⚠ Ошибка при посте {post_id}: {e}. Повторная попытка…")
                try:
                    comments = get_comments(owner_id, post_id, token, date_from, date_to, log_func)
                except Exception as e2:
                    if log_func:
                        log_func(f"❌ Повторная попытка поста {post_id} не удалась: {e2}")
                    continue

            all_comments.extend(comments)
            if log_func:
                log_func(f"📄 Пост {i}/{total_posts} (ID {post_id}) обработан. Всего комментариев: {len(all_comments)}")

            if max_comments and len(all_comments) >= max_comments:
                if log_func:
                    log_func("⚡ Достигнут лимит комментариев, остановка")
                return all_comments[:max_comments]

    return all_comments

# ---------- UI ----------

st.set_page_config(page_title="VK Comment Parser", layout="wide")
st.title("VK Comment Parser")

token = st.text_input("VK API token", type="password")
group_domain = st.text_input("Group domain (например: typical_norilsk)")
post_id_input = st.text_input("Post ID (опционально — если пусто, парсятся все посты)")
max_posts = st.number_input("Максимум постов для парсинга", min_value=1, value=500)
max_comments = st.number_input("Максимум комментариев", min_value=1, value=None)
date_range = st.date_input("Диапазон дат (опционально)", value=[])

date_from, date_to = None, None
if len(date_range) == 2:
    date_from = datetime.combine(date_range[0], datetime.min.time(), tzinfo=timezone.utc)
    date_to = datetime.combine(date_range[1], datetime.max.time(), tzinfo=timezone.utc)

log_container = st.empty()
def log(msg): log_container.text(msg)

# ---------- MAIN ----------

if st.button("Парсить"):
    if not token or not group_domain:
        st.error("Нужны VK API token и domain группы")
        st.stop()

    with st.spinner("Получаем данные…"):
        group_id = get_group_id(group_domain, token, log_func=log)
        if not group_id:
            st.error("❌ Не удалось получить ID группы. Проверьте токен и domain.")
            st.stop()

        owner_id = -group_id

        if post_id_input.strip():
            log(f"📌 Парсим конкретный пост ID {post_id_input}")
            posts = [{"id": int(post_id_input)}]
        else:
            log(f"📌 Загружаем до {max_posts} последних постов группы…")
            posts = get_all_posts(owner_id, token, max_posts=max_posts, log_func=log)
            log(f"📌 Всего постов для обработки: {len(posts)}")

        all_comments = fetch_comments_parallel(
            owner_id,
            posts,
            token,
            max_comments=max_comments,
            date_from=date_from,
            date_to=date_to,
            log_func=log
        )

    log_container.empty()
    df = pd.DataFrame(all_comments)

    if df.empty:
        st.warning("Комментарии не найдены")
    else:
        df["date"] = df["date"].dt.tz_localize(None)  # для Excel
        st.success(f"Получено комментариев: {len(df)}")
        st.dataframe(df, use_container_width=True)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name="Comments")
        processed_data = output.getvalue()

        st.download_button(
            "Скачать Excel",
            processed_data,
            file_name="vk_comments.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )


