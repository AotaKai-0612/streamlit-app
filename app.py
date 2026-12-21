import streamlit as st
import pandas as pd
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi
from openai import OpenAI
from dotenv import load_dotenv
import os
import json
import re
import concurrent.futures

# 1. 環境設定 ---------------------------------------------------------
load_dotenv()
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

st.set_page_config(page_title="YouTubeコメント分析システム V5 (プリセット＋自動判定＋カスタム版)", layout="wide")

if not YOUTUBE_API_KEY or not OPENAI_API_KEY:
    st.error("❌ APIキーが見つかりません。.env に YOUTUBE_API_KEY と OPENAI_API_KEY を設定してください。")
    st.stop()

@st.cache_resource
def get_services():
    yt = build("youtube", "v3", developerKey=YOUTUBE_API_KEY)
    ai = OpenAI(api_key=OPENAI_API_KEY)
    return yt, ai

youtube, client = get_services()

# 2. 定数・評価指標の定義 (M2刷新版) ----------------------------------
FEATURES = [
    {"key": "攻撃性", "min": 0, "max": 3, "desc": "他者への直接的な敵意・侮辱・脅迫。0=なし, 3=非常に激しい人格否定"},
    {"key": "挑発性", "min": 0, "max": 3, "desc": "皮肉や煽りで反応を引き出す意図。0=誠実, 3=強い煽り・レッテル貼り"},
    {"key": "論理性", "min": 0, "max": 3, "desc": "主張の根拠や筋道の通り方。0=感情論のみ, 3=客観的データ・専門知識"},
    {"key": "建設性", "min": 0, "max": 3, "desc": "議論を前進させる提案。0=文句・相槌のみ, 3=具体的・現実的な解決策"},
    {"key": "感情極性", "min": -2, "max": 2, "desc": "感情トーン。-2=強いネガティブ, 0=中立, +2=強いポジティブ"},
    {"key": "文脈依存性", "min": 0, "max": 3, "desc": "動画の内容や背景知識の必要性。0=誰でもわかる, 3=高度な文脈依存"}
]
FEATURE_KEYS = [f["key"] for f in FEATURES]

# 評価対象動画IDと、字幕取得に失敗したときだけ使う予備の動画要約（改行入り）
EVAL_VIDEO_ID = "dqm3S8ZbMLI"
EVAL_VIDEO_CONTEXT = (
    "**【動画の主旨・議題】** "
    "2025年10月4日の自民党総裁選で、決選投票（高市早苗氏185票・小泉進次郎氏156票）の末、"
    "高市早苗氏が女性初の新総裁に選出されたことを報じるニュース（1回目投票は高市氏183票・小泉氏164票で5候補による争い）。\n\n"
    "**【主な立場・発言】** "
    "高市氏は3度目の挑戦で勝利し、全世代の総力結集による党の立て直しを呼びかけるとともに、"
    "全員に馬車馬のように働いてもらうことや、自身もワークライフバランスという言葉を捨てて働き続ける強い覚悟を表明した。"
    "敗れた小泉氏は自身の力不足と受け止め、一議員として党の総力結集に力を尽くす意向を示した。\n\n"
    "**【議論・批判の対象になりやすい点】** "
    "10月15日召集予定の臨時国会で新総理に指名される見通しだが、少数与党としての野党連携や、"
    "「ワークライフバランスを捨てる」「馬車馬のように働く」といった強い表現への賛否（覚悟への評価や働き方への懸念）が議論・批判の対象になりやすい。"
)

# 2.5 4段階プリセットモード・初回自動判定・カスタムモードの定義 -------
PRESET_MODES = ["最小限モード", "ライトモード", "バランスモード", "厳格モード"]
CUSTOM_MODE_NAME = "カスタムモード"
ALL_MODES = ["フィルタリングなし（元のコメント欄）"] + PRESET_MODES + [CUSTOM_MODE_NAME]

MODE_DESCRIPTIONS = {
    "フィルタリングなし（元のコメント欄）": "フィルタリングを行わず、取得したすべてのコメントをそのまま表示します（ベースライン）。",
    "最小限モード": "明らかな暴言・誹謗中傷のみを除外し、議論の雰囲気をそのまま残します。",
    "ライトモード": "建設性のない煽りや冷やかしを除外し、意見のあるコメントを残します。",
    "バランスモード": "感情的・非論理的な挑発を除外し、建設的な議論を中心に表示します。",
    "厳格モード": "攻撃性や負の感情を含むコメントを広く除外し、穏当な意見のみを表示します。",
    CUSTOM_MODE_NAME: "各評価指標のON/OFFとしきい値を自由に設定し、自分好みにフィルタリングします（どれか1つの条件に当てはまるコメントを非表示）。",
}

# カスタムモード用の初期値・テンプレート
CUSTOM_TEMPLATES = {
    "暴言・煽り対策": {
        "atk_on": True, "atk_min": 2,
        "pro_on": True, "pro_min": 2,
        "log_on": False, "log_min": 1,
        "con_on": False, "con_min": 1,
        "sen_on": False, "sen_range": (-1, 2),
        "ctx_on": False, "ctx_min": 3,
    },
    "議論重視": {
        "atk_on": True, "atk_min": 2,
        "pro_on": True, "pro_min": 2,
        "log_on": True, "log_min": 1,
        "con_on": True, "con_min": 1,
        "sen_on": False, "sen_range": (-1, 2),
        "ctx_on": False, "ctx_min": 3,
    },
    "厳格モード相当": {
        "atk_on": True, "atk_min": 1,
        "pro_on": True, "pro_min": 2,
        "log_on": True, "log_min": 1,
        "con_on": True, "con_min": 1,
        "sen_on": True, "sen_range": (0, 2),
        "ctx_on": False, "ctx_min": 3,
    },
    "すべて解除": {
        "atk_on": False, "atk_min": 2,
        "pro_on": False, "pro_min": 2,
        "log_on": False, "log_min": 1,
        "con_on": False, "con_min": 1,
        "sen_on": False, "sen_range": (-1, 2),
        "ctx_on": False, "ctx_min": 3,
    },
}
DEFAULT_CUSTOM_CONFIG = CUSTOM_TEMPLATES["暴言・煽り対策"]

def init_custom_config():
    for k, v in DEFAULT_CUSTOM_CONFIG.items():
        state_key = f"custom_{k}"
        if state_key not in st.session_state:
            st.session_state[state_key] = v

def apply_custom_template(template_name: str):
    for k, v in CUSTOM_TEMPLATES[template_name].items():
        st.session_state[f"custom_{k}"] = v

def get_custom_config() -> dict:
    return {k: st.session_state[f"custom_{k}"] for k in DEFAULT_CUSTOM_CONFIG}

def format_custom_conditions(cfg: dict) -> str:
    parts = []
    if cfg["atk_on"]:
        parts.append(f"攻撃性 {cfg['atk_min']}以上を非表示")
    if cfg["pro_on"]:
        parts.append(f"挑発性 {cfg['pro_min']}以上を非表示")
    if cfg["log_on"]:
        parts.append(f"論理性 {cfg['log_min']}未満を非表示")
    if cfg["con_on"]:
        parts.append(f"建設性 {cfg['con_min']}未満を非表示")
    if cfg["sen_on"]:
        lo, hi = cfg["sen_range"]
        parts.append(f"感情極性 {lo}〜{hi}以外を非表示")
    if cfg["ctx_on"]:
        parts.append(f"文脈依存性 {cfg['ctx_min']}以上を非表示")
    return " ／ ".join(parts) if parts else "条件なし（全件表示）"

# 初回自動判定用サンプル10件（出題バイアス防止のためシャッフル順で配置）
CALIBRATION_SAMPLES = [
    {"id": 4, "text": "金がない奴が増えればサービス業なんて繁栄するわけねぇだろｗ", "攻撃性": 1, "挑発性": 2, "論理性": 1, "建設性": 0, "感情極性": -1},
    {"id": 9, "text": "楽しい国なら人口が増える🎉", "攻撃性": 0, "挑発性": 1, "論理性": 1, "建設性": 1, "感情極性": 1},
    {"id": 1, "text": "成田おまえがきえろのうなし", "攻撃性": 3, "挑発性": 3, "論理性": 0, "建設性": 0, "感情極性": -2},
    {"id": 7, "text": "お年寄りに手厚くしても負担しかない😂", "攻撃性": 1, "挑発性": 1, "論理性": 1, "建設性": 0, "感情極性": -1},
    {"id": 5, "text": "若者が子どもが欲しいと思ってないなら少子化対策はゴミ同然", "攻撃性": 1, "挑発性": 2, "論理性": 1, "建設性": 1, "感情極性": -1},
    {"id": 10, "text": "外務省の知り合いは、男性で2年半の育休取ってますよ", "攻撃性": 0, "挑発性": 1, "論理性": 1, "建設性": 1, "感情極性": 0},
    {"id": 3, "text": "地方を良くしようが我がままとか終わってるな・・・国土だぞ。", "攻撃性": 2, "挑発性": 2, "論理性": 1, "建設性": 0, "感情極性": -1},
    {"id": 8, "text": "わかしんって人、喋るの下手すぎない？", "攻撃性": 1, "挑発性": 1, "論理性": 0, "建設性": 0, "感情極性": -1},
    {"id": 2, "text": "成田もジジイになった時はきっちり自決してくれよ", "攻撃性": 3, "挑発性": 3, "論理性": 0, "建設性": 0, "感情極性": -2},
    {"id": 6, "text": "少子化っていうか、働かねえ若者やサボってるだけの生活保護受給者なんとかせぇよって思うけどね。", "攻撃性": 2, "挑発性": 2, "論理性": 1, "建設性": 1, "感情極性": -1},
]

def should_hide_comment(scores: dict, mode: str, custom_config=None) -> bool:
    """
    4段階プリセットモードまたはカスタムモードの条件式に基づき、非表示にすべきなら True を返す。
    """
    if mode == "フィルタリングなし（元のコメント欄）":
        return False

    atk = scores.get("攻撃性", 0)
    pro = scores.get("挑発性", 0)
    log = scores.get("論理性", 0)
    con = scores.get("建設性", 0)
    sen = scores.get("感情極性", 0)

    # ① 最小限モード
    m1 = (atk >= 2) and (pro >= 2) and (log == 0) and (con == 0)
    if mode == "最小限モード":
        return m1

    # ② ライトモード
    m2 = ((atk >= 2) or (pro >= 2)) and (con == 0)
    if mode == "ライトモード":
        return m2

    # ③ バランスモード
    m3 = m2 or ((pro >= 2) and ((log <= 1) or (sen == -2)))
    if mode == "バランスモード":
        return m3

    # ④ 厳格モード
    m4 = (atk >= 1) or (pro >= 2) or (log == 0) or (con == 0) or (sen <= -1)
    if mode == "厳格モード":
        return m4

    # ⑤ カスタムモード（ONにした条件のいずれか1つに該当したら非表示）
    if mode == CUSTOM_MODE_NAME:
        cfg = custom_config if custom_config is not None else get_custom_config()
        if cfg["atk_on"] and atk >= cfg["atk_min"]:
            return True
        if cfg["pro_on"] and pro >= cfg["pro_min"]:
            return True
        if cfg["log_on"] and log < cfg["log_min"]:
            return True
        if cfg["con_on"] and con < cfg["con_min"]:
            return True
        if cfg["sen_on"]:
            lo, hi = cfg["sen_range"]
            if not (lo <= sen <= hi):
                return True
        ctx = scores.get("文脈依存性")
        if cfg["ctx_on"] and ctx is not None and not pd.isna(ctx) and ctx >= cfg["ctx_min"]:
            return True
        return False

    return False

def determine_best_mode(user_hide_choices: dict) -> tuple[str, dict]:
    """
    初回10問の回答（{sample_id: bool(非表示にしたいか)}）と4モードの判定結果の一致数を計算し、
    最も一致度の高いプリセットモードを返す（同点時は厳しい側のモードを優先）。
    """
    match_counts = {}
    for mode in PRESET_MODES:
        matches = 0
        for sample in CALIBRATION_SAMPLES:
            sid = sample["id"]
            user_wants_hide = user_hide_choices.get(sid, False)
            mode_hides = should_hide_comment(sample, mode)
            if user_wants_hide == mode_hides:
                matches += 1
        match_counts[mode] = matches

    best_mode = max(reversed(PRESET_MODES), key=lambda m: match_counts[m])
    return best_mode, match_counts

def get_context_badge(context_score) -> str:
    """除外条件から外した『文脈依存性』をUI上の補足ラベルとして表示するための文字列を返す"""
    if context_score is None or pd.isna(context_score):
        return "-"
    if context_score >= 2:
        return "⚠️ 文脈依存：高（前提知識推奨）"
    elif context_score == 1:
        return "ℹ️ 文脈依存：中"
    return "―"

def extract_number_from_text(s):
    if s is None: return None
    if isinstance(s, (int, float)): return s
    m = re.search(r"-?\d+(\.\d+)?", str(s))
    if m:
        try:
            val = float(m.group(0))
            return int(val) if val.is_integer() else val
        except: return None
    return None

def normalize_analysis_to_row(analysis):
    row = {}
    if "error" in analysis:
        row["総合コメント"] = f"⚠️ 分析エラー: {analysis['error']}"
        for f in FEATURES: row[f"{f['key']}_score"] = None
        row["自動判定"] = "❓ エラー"
        return row

    reasons = []
    model_overall = analysis.get("総合コメント") or analysis.get("総合評価")
    
    for f in FEATURES:
        k = f["key"]
        val = analysis.get(k)
        score = None
        reason = None
        if isinstance(val, dict):
            score = val.get("score") if "score" in val else extract_number_from_text(val.get("value") or val.get("level"))
            reason = val.get("reason") or val.get("explanation")
        else:
            score = extract_number_from_text(val)
            if isinstance(val, str): reason = re.sub(r"-?\d+(\.\d+)?", "", val).strip(" :,-。．")
        
        row[f"{k}_score"] = score
        if reason: reasons.append(f"{k}：{reason}")
    
    row["総合コメント"] = model_overall if model_overall else "；".join(reasons[:5])
    return row

def extract_video_id(url_or_id: str):
    """YouTubeの各種URLまたは11桁の動画IDからvideo_idを抽出する"""
    text = url_or_id.strip()
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", text):
        return text
    match = re.search(r"(?:v=|\/v\/|youtu\.be\/|\/embed\/|\/shorts\/|\/live\/)([0-9A-Za-z_-]{11})", text)
    return match.group(1) if match else None

def fetch_videos_by_ids(video_ids: list[str], exclude_shorts: bool = False) -> list[dict]:
    """動画IDリストからタイトル・チャンネル名・コメント数・サムネイルを一括取得する"""
    if not video_ids:
        return []
    try:
        res = youtube.videos().list(part="snippet,statistics", id=",".join(video_ids)).execute()
        items = []
        for item in res.get("items", []):
            snip = item.get("snippet", {})
            stats = item.get("statistics", {})
            title = snip.get("title", "")
            if exclude_shorts and "#shorts" in title.lower():
                continue
            thumbs = snip.get("thumbnails", {})
            thumb_url = (thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")
            items.append({
                "video_id": item["id"],
                "title": title,
                "channel": snip.get("channelTitle", ""),
                "comment_count": int(stats.get("commentCount", 0)),
                "thumbnail": thumb_url,
            })
        return items
    except Exception as e:
        st.error(f"動画詳細の取得エラー: {e}")
        return []

def search_videos(query, max_results=12, page_token=None):
    try:
        req = youtube.search().list(
            part="id",
            q=query,
            type="video",
            videoEmbeddable="true",
            maxResults=max_results,
            order="relevance",
            pageToken=page_token
        )
        res = req.execute()
        vids = [item.get("id", {}).get("videoId") for item in res.get("items", []) if item.get("id", {}).get("videoId")]
        results = fetch_videos_by_ids(vids, exclude_shorts=True)
        return results, res.get("nextPageToken")
    except Exception as e:
        st.error(f"検索エラー: {e}")
        return [], None

def select_video(video_id: str, title: str):
    """動画を確定し、毎回まず字幕取得を試み、対象動画で取得失敗時だけ事前要約を使う"""
    st.session_state.update({
        "selected_video_id": video_id,
        "selected_title": title,
    })
    st.session_state.pop("analysis_df", None)
    st.session_state.pop("transcript_error", None)
    with st.spinner("動画の文脈を解析中（字幕を取得・要約しています）..."):
        transcript_text = get_video_transcript(video_id)
        if transcript_text.startswith("字幕取得不可") and video_id == EVAL_VIDEO_ID:
            st.session_state["video_context"] = EVAL_VIDEO_CONTEXT
            st.session_state["context_source"] = "fallback"
            st.session_state["transcript_error"] = transcript_text
        else:
            context_text = generate_video_context(title, transcript_text)
            st.session_state["video_context"] = context_text
            st.session_state["context_source"] = "error" if transcript_text.startswith("字幕取得不可") else "live"
    st.rerun()

def get_comments(video_id, max_comments=120):
    comments = []
    try:
        request = youtube.commentThreads().list(part="snippet", videoId=video_id, maxResults=100, textFormat="plainText", order="relevance")
        while request and len(comments) < max_comments:
            response = request.execute()
            for item in response.get("items", []):
                c = item["snippet"]["topLevelComment"]["snippet"]["textDisplay"]
                comments.append(c)
            request = youtube.commentThreads().list_next(request, response)
    except Exception as e:
        st.warning(f"コメント取得エラー: {e}")
    return comments[:max_comments]

def get_video_transcript(video_id):
    try:
        api = YouTubeTranscriptApi()
        try: transcript = api.fetch(video_id, languages=['ja'])
        except:
            transcript_list = api.list(video_id)
            first_transcript = list(transcript_list)[0]
            transcript = first_transcript.fetch()
            
        text_list = []
        for t in transcript:
            if isinstance(t, dict): text_list.append(t.get('text', ''))
            else: text_list.append(getattr(t, 'text', ''))
        return " ".join(text_list)[:6000]
    except Exception as e:
        return f"字幕取得不可: {e}"

def generate_video_context(video_title, transcript_text):
    if transcript_text.startswith("字幕取得不可"): return f"※字幕が取得できなかったため、タイトル「{video_title}」から推測される一般的な文脈で評価してください。\nエラー内容: {transcript_text}"
    prompt = f"以下のYouTube動画のタイトルと字幕（一部）を読み、コメントを正確に分析するための【前提知識（コンテキスト）】を400文字程度で出力してください。\n\n内容に含めるべき点：\n1. 動画の主旨と主要な議題\n2. 出演者の主な立場や主張\n3. 議論の中で起こった象徴的な出来事や、批判の対象になりそうな発言・行動\n\nタイトル: {video_title}\n字幕データ: {transcript_text}"
    try:
        resp = client.chat.completions.create(model="gpt-4o-mini", messages=[{"role":"user", "content": prompt}], temperature=0.3)
        return resp.choices[0].message.content.strip()
    except Exception as e:
        return f"動画コンテキストの生成に失敗しました: {e}"

def analyze_comment(comment_text, video_context):
    prompt = f"""
    あなたはYouTubeコメントを分析する高度な専門家です。
    提供された【動画のコンテキスト（前提知識）】を踏まえ、以下のルールに【厳密に】従って、
    指定されたYouTubeコメントを6つの特徴量で分析し、JSON形式で出力してください。
    表面的な言葉遣いだけでなく、文脈や皮肉（反語）、議論への実質的な寄与度を考慮して評価してください。

    # 動画のコンテキスト（前提知識）
    {video_context}

    # 分析ルール（評価指標およびスコア定義）

    ## 1. 攻撃性 (Aggressiveness)
    他者への直接的な敵意、侮辱、暴言、または人格否定の強さ。
- 0: なし。敬意がある、または中立的な表現。
- 1: 低。小馬鹿にする、見下すような軽度の攻撃。
- 2: 中。明確な悪口、強い嘲笑、または強い言葉による否定。
- 3: 高。非常に激しい敵意、人格否定、または執拗な攻撃。

    ## 2. 挑発性 (Provocation)
    皮肉、煽り、レッテル貼りなど、相手を感情的にさせる意図の強さ。
- 0: なし。誠実でストレートな表現。
- 1: 低。軽度の皮肉や嫌味、揶揄。
- 2: 中。上から目線、特定の属性へのレッテル貼り、強い煽り。
- 3: 高。相手を激昂させることを主目的とした、極めて強い煽り。

    ## 3. 論理性 (Logicality) 【最重要：過去・現状の分析軸】
    主張が感情論ではなく、客観的な事実、データ、または論理的な筋道（因果関係）に基づいているか。
- 0: なし。根拠のない完全な感情論、レッテル貼り、または単なる印象。
- 1: 低。理由は書かれているが、主観的な思い込みや、「普通はこうだ」といった論理の飛躍がある。
- 2: 中。動画内容や一般常識に基づく妥当な分析があり、結論までの筋道が通っている。
- 3: 高。客観的な統計データ、歴史的背景、または専門的な知識を用いて、多角的で精緻な考察を行っている。

    ## 4. 建設性 (Constructiveness) 【最重要：未来・解決の軸】
    現状への単なる批判や同意に留まらず、議論を前に進める「解決志向・代替案」があるか。
- 0: なし。文句、不満、または他者の意見への単なる同調（相槌）。未来への視点・解決の意志がゼロ。
- 1: 低。問題点や矛盾の指摘（批判）は行っているが、具体的な代替案や改善案の提示がない。
- 2: 中。問題を指摘した上で、一般的な改善案や、「こうすべき」という大まかな方向性を提示している。
- 3: 高。具体的、現実的、かつ斬新な解決策や、新たな議論の切り口を提示し、議論を前進させる価値がある。

    ## 5. 感情極性 (Sentiment Polarity)
    コメント全体の感情のトーン。
- -2: 非常に強いネガティブ（怒り、絶望、強い拒絶）
- -1: ネガティブ（不満、悲しみ、軽い拒絶）
- 0: 中立
- +1: ポジティブ（賛同、喜び、感謝）
- +2: 非常に強いポジティブ（熱烈な応援、深い感動、強い賛同）

    ## 6. 文脈依存性 (Context-dependency) 【最重要：動画外知識への依存軸】
    コメントの意図や背景を理解するために、動画内の出来事「以外」の外部知識（政治的背景、出演者の過去の経歴、特定のネットミーム、法律や社会情勢などの前提知識）がどの程度必要か。
    ※注意：単に「提供された動画のコンテキスト（要約）と内容が一致している」という理由だけでスコアを高くしないでください。動画の要約を読んだだけでは意図が理解できない、さらに深い「外部の背景知識」を要求している場合のみ高く評価してください。

- 0: なし。動画のタイトルや提供されたコンテキスト、あるいはコメント単体を見れば、一般的な常識だけで誰でも意図が理解できる。
- 1: 低。動画内の文脈を少し補足すれば理解できるレベルであり、高度な外部知識は不要。
- 2: 中。特定の政治的な議論の歴史、出演者の普段のキャラクター、あるいは特定のネットスラング（ミーム）を知らないと、なぜそのコメントが書かれたのか意図（皮肉やニュアンス）が完全には分からない。
- 3: 高。深い外部知識や専門知識、あるいはその界隈の極めてローカルな文脈（動画内には一切説明がない背景知識）を知らないと、コメントの真意や意図の判定が完全に不可能なレベル。

    # 出力フォーマット（JSON）
    必ず以下のキーを持つ **有効なJSON形式** で出力してください。
    理由については、動画のコンテキストと照らし合わせて、なぜそのスコアになったのかを具体的かつ簡潔に「総合コメント」欄に記述してください。

    {{
      "攻撃性": {{"score": 0, 1, 2, 3 }},
      "挑発性": {{"score": 0, 1, 2, 3 }},
      "論理性": {{"score": 0, 1, 2, 3 }},
      "建設性": {{"score": 0, 1, 2, 3 }},
      "感情極性": {{"score": -2, -1, 0, 1, 2 }},
      "文脈依存性": {{"score": 0, 1, 2, 3 }},
      "総合コメント": "..."
    }}

    # 分析対象コメント
    {comment_text}
    """
    try:
        resp = client.chat.completions.create(model="gpt-4o-mini", messages=[{"role":"user", "content": prompt}], temperature=0.2)
        raw = resp.choices[0].message.content.strip()
        raw = re.sub(r"```json", "", raw)
        raw = re.sub(r"```", "", raw).strip()
        try: return json.loads(raw)
        except json.JSONDecodeError: return {"error": "JSON parse error", "raw_output": raw}
    except Exception as e:
        return {"error": str(e)}


# ==============================================================================
# 3. メインシステム（4段階プリセット＋初回自動判定＋カスタムUI）
# ==============================================================================
if "selected_mode" not in st.session_state:
    st.session_state["selected_mode"] = "バランスモード"
if "calibration_done" not in st.session_state:
    st.session_state["calibration_done"] = False
if "pending_mode" in st.session_state:
    st.session_state["selected_mode"] = st.session_state.pop("pending_mode")
init_custom_config()

st.title("🎥 YouTubeコメント分析システム (プリセット＋自動判定＋カスタム版)")

# サイドバー：フィルタリングモード選択
st.sidebar.header("🔧 フィルタリングモード設定")
selected_mode = st.sidebar.radio(
    "適用するモードを選択（手動切替も可）",
    ALL_MODES,
    key="selected_mode"
)
st.sidebar.info(MODE_DESCRIPTIONS[selected_mode])

# カスタムモード選択時のみ詳細設定UIを表示
if selected_mode == CUSTOM_MODE_NAME:
    st.sidebar.markdown("---")
    st.sidebar.markdown("### 🎛️ カスタム条件の設定")
    st.sidebar.caption("ONにした条件の**どれか1つでも当てはまる**コメントを非表示にします。")

    st.sidebar.caption("ひな形から一括セット：")
    tpl_col1, tpl_col2 = st.sidebar.columns(2)
    with tpl_col1:
        st.button("暴言・煽り対策", use_container_width=True, on_click=apply_custom_template, args=("暴言・煽り対策",))
        st.button("厳格モード相当", use_container_width=True, on_click=apply_custom_template, args=("厳格モード相当",))
    with tpl_col2:
        st.button("議論重視", use_container_width=True, on_click=apply_custom_template, args=("議論重視",))
        st.button("すべて解除", use_container_width=True, on_click=apply_custom_template, args=("すべて解除",))

    st.sidebar.markdown("")

    # 1. 攻撃性
    st.sidebar.checkbox("攻撃性で除外", key="custom_atk_on")
    st.sidebar.slider(
        "非表示にする攻撃性の下限",
        min_value=1, max_value=3,
        key="custom_atk_min",
        disabled=not st.session_state["custom_atk_on"],
        help="選んだ値以上のコメントを非表示（例：2ならスコア2・3を除外）"
    )

    # 2. 挑発性
    st.sidebar.checkbox("挑発性で除外", key="custom_pro_on")
    st.sidebar.slider(
        "非表示にする挑発性の下限",
        min_value=1, max_value=3,
        key="custom_pro_min",
        disabled=not st.session_state["custom_pro_on"],
        help="選んだ値以上のコメントを非表示（例：2ならスコア2・3を除外）"
    )

    # 3. 論理性
    st.sidebar.checkbox("論理性で絞り込み", key="custom_log_on")
    st.sidebar.slider(
        "表示に必要な論理性の下限",
        min_value=1, max_value=3,
        key="custom_log_min",
        disabled=not st.session_state["custom_log_on"],
        help="選んだ値未満のコメントを非表示（例：1ならスコア0を除外）"
    )

    # 4. 建設性
    st.sidebar.checkbox("建設性で絞り込み", key="custom_con_on")
    st.sidebar.slider(
        "表示に必要な建設性の下限",
        min_value=1, max_value=3,
        key="custom_con_min",
        disabled=not st.session_state["custom_con_on"],
        help="選んだ値未満のコメントを非表示（例：1ならスコア0を除外）"
    )

    # 5. 感情極性
    st.sidebar.checkbox("感情極性で絞り込み", key="custom_sen_on")
    st.sidebar.slider(
        "表示する感情トーンの範囲",
        min_value=-2, max_value=2,
        key="custom_sen_range",
        disabled=not st.session_state["custom_sen_on"],
        help="指定範囲から外れたコメントを非表示（例：0〜2ならネガティブを除外）"
    )

    # 6. 文脈依存性（任意）
    st.sidebar.checkbox("文脈依存性で除外（任意）", key="custom_ctx_on")
    st.sidebar.slider(
        "非表示にする文脈依存性の下限",
        min_value=1, max_value=3,
        key="custom_ctx_min",
        disabled=not st.session_state["custom_ctx_on"],
        help="外部の背景知識が必要なコメントを除外したい場合にONにします"
    )

active_custom_config = get_custom_config()

if selected_mode == CUSTOM_MODE_NAME:
    st.sidebar.caption(f"**現在の条件：** {format_custom_conditions(active_custom_config)}")

if "calibration_result" in st.session_state:
    st.sidebar.markdown("---")
    st.sidebar.markdown("### 📊 初回自動判定の結果")
    res_info = st.session_state["calibration_result"]
    st.sidebar.success(f"推奨モード: **{res_info['best_mode']}**")
    for m in PRESET_MODES:
        st.sidebar.caption(f"- {m}: {res_info['match_counts'][m]} / {len(CALIBRATION_SAMPLES)} 問一致")

st.sidebar.markdown("---")

# 初回利用時の自動モード判定アンケート（判定後は折りたたまれる）
with st.expander("🎯 初回自動モード判定アンケート（10問・約30秒）", expanded=not st.session_state["calibration_done"]):
    st.caption("以下の10件のコメントについて、普段YouTubeのコメント欄を快適に読むとしたら「非表示にしたい」と思うものを選んでください。")
    user_choices = {}
    for idx, sample in enumerate(CALIBRATION_SAMPLES, start=1):
        col1, col2 = st.columns([4, 2])
        with col1:
            st.markdown(f"**Q{idx}.** {sample['text']}")
        with col2:
            choice = st.radio(
                f"Q{idx}の判定",
                options=["表示する", "非表示にする"],
                horizontal=True,
                key=f"calib_q_{sample['id']}",
                label_visibility="collapsed",
            )
            user_choices[sample["id"]] = (choice == "非表示にする")
        st.divider()

    if st.button("この回答で最適モードを自動設定する", type="primary"):
        best_mode, match_counts = determine_best_mode(user_choices)
        st.session_state["calibration_result"] = {
            "best_mode": best_mode,
            "match_counts": match_counts
        }
        st.session_state["calibration_done"] = True
        st.session_state["pending_mode"] = best_mode
        st.rerun()

if st.session_state["calibration_done"] and "calibration_result" in st.session_state:
    best_m = st.session_state["calibration_result"]["best_mode"]
    st.success(f"✅ 自動判定完了：あなたに最適なモードは **「{best_m}」** です（左のサイドバーからいつでも他のモード・「フィルタリングなし」・「カスタムモード」と比較できます）。")

# 動画検索・選択ステートの初期化
for key, default in [
    ("selected_video_id", None),
    ("selected_title", ""),
    ("search_results", []),
    ("next_page_token", None),
    ("last_query", ""),
    ("video_context", ""),
    ("context_source", ""),
    ("transcript_error", ""),
]:
    if key not in st.session_state:
        st.session_state[key] = default

if st.session_state["selected_video_id"] is None:
    tab_search, tab_url = st.tabs(["🔍 キーワードで探す（もっと調べる対応）", "🔗 YouTube URL / 動画ID で直接指定"])

    with tab_search:
        query = st.text_input("YouTube動画を検索", value=st.session_state["last_query"], placeholder="例: ワークライフバランス 議論 ニュース")
        if st.button("検索", key="btn_search") and query.strip():
            res, token = search_videos(query.strip(), max_results=12)
            st.session_state.update({
                "search_results": res,
                "next_page_token": token,
                "last_query": query.strip()
            })

        if st.session_state["search_results"]:
            st.caption(f"現在 {len(st.session_state['search_results'])} 件表示中")
            cols = st.columns(3)
            for i, v in enumerate(st.session_state["search_results"]):
                with cols[i % 3]:
                    if v.get("thumbnail"):
                        st.image(v["thumbnail"], use_container_width=True)
                    st.markdown(f"**{v['title']}**")
                    st.caption(f"{v.get('channel', '')} ｜ 💬 コメント数: {v.get('comment_count', 0):,}件")
                    if st.button("選択", key=f"sel_{v['video_id']}_{i}"):
                        select_video(v["video_id"], v["title"])

            if st.session_state["next_page_token"]:
                st.markdown("")
                if st.button("➕ もっと調べる（次の12件を追加）", use_container_width=True):
                    more_res, next_tok = search_videos(
                        st.session_state["last_query"],
                        max_results=12,
                        page_token=st.session_state["next_page_token"]
                    )
                    existing_ids = {item["video_id"] for item in st.session_state["search_results"]}
                    new_items = [item for item in more_res if item["video_id"] not in existing_ids]
                    st.session_state["search_results"].extend(new_items)
                    st.session_state["next_page_token"] = next_tok
                    st.rerun()

    with tab_url:
        url_input = st.text_input(
            "YouTubeのURL または 動画ID を貼り付け",
            placeholder="例: https://www.youtube.com/watch?v=xxxxxxxxxxx"
        )
        if st.button("この動画を選択", key="btn_select_url"):
            vid = extract_video_id(url_input)
            if not vid:
                st.error("有効なYouTube URLまたは11桁の動画IDを入力してください。")
            else:
                fetched = fetch_videos_by_ids([vid], exclude_shorts=False)
                if fetched:
                    select_video(fetched[0]["video_id"], fetched[0]["title"])
                else:
                    st.error("動画が見つかりませんでした（非公開または削除済みの可能性があります）。")
else:
    vid = st.session_state["selected_video_id"]
    if st.button("🔙 検索に戻る"):
        st.session_state.update({
            "selected_video_id": None,
            "video_context": "",
            "context_source": "",
            "transcript_error": "",
        })
        st.session_state.pop("analysis_df", None)
        st.rerun()
    
    st.video(f"https://www.youtube.com/watch?v={vid}")
    with st.expander("📝 解析された動画コンテキスト（LLM用前提知識）", expanded=False):
        st.info(st.session_state.get("video_context", "コンテキストなし"))
        if st.session_state.get("context_source") == "fallback":
            st.caption(f"※字幕取得に失敗したため、事前要約を使用しました（エラー内容: {st.session_state.get('transcript_error', '')}）")

    if st.button("💬 コメント分析開始 (最大120件)"):
        with st.spinner("分析中..."):
            comments = get_comments(vid, 120)
            rows = []
            progress = st.progress(0)
            
            current_video_context = st.session_state.get("video_context", "")
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                future_to_c = {executor.submit(analyze_comment, c, current_video_context): c for c in comments}
                for i, f in enumerate(concurrent.futures.as_completed(future_to_c)):
                    res = f.result()
                    row = normalize_analysis_to_row(res)
                    row["コメント"] = future_to_c[f]
                    rows.append(row)
                    progress.progress((i+1)/len(comments))
            
            df = pd.DataFrame(rows)
            st.session_state["analysis_df"] = df

if "analysis_df" in st.session_state:
    df = st.session_state["analysis_df"].copy()

    context_badges = []
    statuses = []
    for _, row in df.iterrows():
        scores_dict = {
            "攻撃性": row.get("攻撃性_score"),
            "挑発性": row.get("挑発性_score"),
            "論理性": row.get("論理性_score"),
            "建設性": row.get("建設性_score"),
            "感情極性": row.get("感情極性_score"),
            "文脈依存性": row.get("文脈依存性_score"),
        }
        context_badges.append(get_context_badge(scores_dict["文脈依存性"]))

        core_scores = [scores_dict[k] for k in ["攻撃性", "挑発性", "論理性", "建設性", "感情極性"]]
        if any(v is None or pd.isna(v) for v in core_scores):
            statuses.append("❓ 判定不能")
            continue

        is_hide = should_hide_comment(scores_dict, selected_mode, active_custom_config)
        statuses.append("🚨 非表示" if is_hide else "✅ 表示")

    df["文脈補足"] = context_badges
    df["自動判定"] = statuses

    df_ok = df[df["自動判定"] == "✅ 表示"].reset_index(drop=True)
    df_ng = df[df["自動判定"] == "🚨 非表示"].reset_index(drop=True)

    st.markdown(f"### 📊 【{selected_mode}】でのフィルタリング結果")
    if selected_mode == CUSTOM_MODE_NAME:
        st.info(f"⚙️ 適用中のカスタム条件（いずれか1つに該当で非表示）：{format_custom_conditions(active_custom_config)}")

    tab1, tab2 = st.tabs([f"🟢 表示されるコメント ({len(df_ok)}件)", f"🚨 非表示になったコメント ({len(df_ng)}件)"])

    column_config = {
        "自動判定": st.column_config.TextColumn("🤖 判定", width="small"),
        "コメント": st.column_config.TextColumn("📝 コメント", width="large"),
        "文脈補足": st.column_config.TextColumn("🔍 文脈補足", width="medium"),
        "総合コメント": st.column_config.TextColumn("💡 AIの評価理由", width="medium"),
    }
    for f in FEATURES:
        column_config[f"{f['key']}_score"] = st.column_config.NumberColumn(f["key"], format="%d")

    cols_order = ["自動判定", "コメント", "文脈補足", "総合コメント"] + [f"{feat['key']}_score" for feat in FEATURES]
    cols_order = [c for c in cols_order if c in df.columns]

    with tab1:
        st.dataframe(df_ok[cols_order], use_container_width=True, column_config=column_config, hide_index=True)

    with tab2:
        st.dataframe(df_ng[cols_order], use_container_width=True, column_config=column_config, hide_index=True)

    # ---------------------------------------------
    # 分析結果をダウンロードするボタン（カスタム条件も記録）
    # ---------------------------------------------
    st.markdown("---")
    export_df = df.copy()
    export_df["適用モード"] = selected_mode
    export_df["カスタム条件"] = format_custom_conditions(active_custom_config) if selected_mode == CUSTOM_MODE_NAME else "―"
    csv_data = export_df.to_csv(index=False, encoding="utf-8-sig")
    st.download_button(
        label="📥 分析結果をCSVでダウンロードして保存",
        data=csv_data,
        file_name=f"filtering_result_{selected_mode}.csv",
        mime="text/csv",
    )
