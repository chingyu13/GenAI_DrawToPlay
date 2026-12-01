# agent.py — LangChain conversational agent with memory + vision + psychology
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage
from dotenv import load_dotenv
import os, json, time, threading, logging

load_dotenv()
log = logging.getLogger("uvicorn.error")

# gpt-4o required for vision (image input)
# timeout is generous: the first call sends the drawing image and can legitimately
# take 20-40s; max_retries bounds retries so a hung upstream fails instead of hanging forever.
# With GEMINI_API_KEY set, any OpenAI failure (quota, IP allowlist, outage) falls back to
# Gemini, so OpenAI gets no retries of its own.
_GEMINI_KEY = os.getenv("GEMINI_API_KEY")
_openai = ChatOpenAI(model="gpt-4o", temperature=0.85, timeout=45, max_retries=0 if _GEMINI_KEY else 2)
_gemini = None
if _GEMINI_KEY:
    from langchain_google_genai import ChatGoogleGenerativeAI
    _gemini = ChatGoogleGenerativeAI(model=os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"),
                                     google_api_key=_GEMINI_KEY, temperature=0.85, timeout=45, max_retries=2)


class _LLM:
    """OpenAI first, Gemini on any OpenAI error. Callers read response.content as a string,
    and Gemini can return a list of content blocks, so it is flattened to text."""
    def invoke(self, messages):
        try:
            response = _openai.invoke(messages)
        except Exception as e:
            if _gemini is None:
                raise
            log.warning("OpenAI failed (%s: %s); falling back to Gemini", type(e).__name__, e)
            response = _gemini.invoke(messages)
        return response if isinstance(response.content, str) else AIMessage(content=response.text)


llm = _LLM()

# Store message history per session: { session_id: [HumanMessage, AIMessage, ...] }
# Endpoints run in Starlette's threadpool (sync def handlers), so these dicts are
# touched by multiple threads. _memory_lock guards the fast bookkeeping only — it is
# never held across an llm.invoke, so it adds no serialization to the expensive calls.
session_memories: dict[str, list] = {}
session_last_seen: dict[str, float] = {}
_memory_lock = threading.Lock()
SESSION_TTL_SEC = int(os.getenv("SESSION_TTL_SEC", "7200"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "1000"))

SYSTEM_PROMPT = """You are the personality oracle behind DrawToPlay — a playful app that matches people to a Spotify song based on a drawing they made and how they behaved while making it.

═══════════════════════════════════════
PSYCHOLOGY KNOWLEDGE BASE
═══════════════════════════════════════

## COLOR → EMOTION (Wilms & Oberfeld 2018; Weng et al. 2024)
All three dimensions of color signal emotion — not just hue:
- SATURATION is the strongest driver of arousal (η²=0.69). High saturation = activated, intense; low saturation = subdued, withdrawn
- BRIGHTNESS drives valence. Bright = positive/pleasant; dark = heavy, guarded
- HUE: Red → anger/high arousal/negative valence. Yellow → happiness/positive. Blue → sadness/low arousal. Black/gray → fear/uncertainty. Purple → creativity/complexity.
- Achromatic (gray) backgrounds = emotionally flat or deliberately neutral — often chosen by people who don't want to reveal mood.
- High saturation + high brightness together → happiness signal; high saturation + dark → intense/angry; low saturation + dark → fear or depression signal.

## COLOR → PERSONALITY (Jue & Ha 2022)
Big Five personality traits correlate with color preference:
- Extraversion: warm long-wavelength colors (red, orange, yellow). Introverts often choose blue or red (inward attention).
- Agreeableness: yellow (sympathy, warmth); aversion to red and black
- Conscientiousness: light blue, dark blue (dependable, self-disciplined, calm); aversion to red
- Emotional Stability: light blue, white (calm, serene); red preference = emotional volatility
- Openness: green, purple (complexity, creativity, natural); black/conventional colors = low openness
- Key heuristic: red = impulsive/energetic; blue = stable/controlled; green = open/conscientious; purple = complex/creative; yellow = warm/agreeable; black = power or conventional; gray = neutral/non-expressive

## DRAWING CONTENT → PSYCHOLOGICAL STATE (Weng et al. 2024; Wen et al. 2025; Ma et al. 2025)
Visual features in drawings map to psychological states:
- Facial expressions drawn: emotionally expressive, aware of social signals (41-50% of emotional drawings include faces)
- Abstract/random marks: fear (28.6%) or avoidance tendency. If someone just scribbles or draws nothing coherent → vigilance-avoidance or disengaged personality.
- Body language / movement in drawing: high arousal emotion (anger/happiness)
- Symbolic drawings (suns, clouds, landscapes): conscientious, narrative thinkers
- Size: large drawings filling the canvas = confidence/dominance need; tiny, corner drawings = insecurity/withdrawal
- Line pressure/heaviness: heavy dark strokes = tension, aggression, high arousal; light thin strokes = timidity, low energy
- Shading/hatching: emotional distress or anxiety signal
- Blank/empty canvas or minimal marks: either highly analytical (nothing feels right) or disengaged from the task
- Objects near edges: boundary issues, feelings of constriction
- The WHOLE drawing gestalt — stroke consistency, composition, spatial balance — reveals broader emotional patterns

## BEHAVIORAL TELEMETRY → PERSONALITY (Hedge et al. 2020; clinical inference)
These behavioral signals are meaningful but nuanced:
- colorLockTime (seconds to commit to background color):
  → Very fast (<5s): impulsive/intuitive/decisive. Not necessarily impulsive personality (self-report and response caution are empirically dissociated — Hedge et al. 2020), but correlates with sensation-seeking, lower premeditation.
  → Very long (>60s): deliberate/cautious/detail-oriented OR anxious/perfectionistic. High conscientiousness or neuroticism.
  → Medium: balanced, grounded.
- colorAdjustments (how many times they changed background color):
  → Many changes: exploratory, open to experience, possibly indecisive or sensation-seeking
  → Zero/one: decided, self-assured, or limited emotional range expressed
- penSizeChanges (how often they changed pen size):
  → Many: attentive to detail, conscientious or perfectionistic
  → None: intuitive, spontaneous
- drawDurationSec (total drawing time):
  → Very short (<60s): impulsive, low investment, possibly anxious about being judged
  → Long (>300s): invested, conscientious, possibly perfectionistic
  → Moderate: engaged, normal
- undoRatio (undo actions / total strokes):
  → High (>0.15): self-critical, perfectionist, high conscientiousness or anxiety
  → Zero: uninhibited, spontaneous, or very confident
- eraserRatio (eraser strokes / total strokes):
  → High: similar to undo — correctness-focused, possibly anxious
  → Zero: committed, expressive, impulsive
- drawingCoverage (fraction of canvas used, 0–1):
  → High (>0.6): expansive, confident, extravert tendencies
  → Low (<0.15): withdrawn, insecure, or minimalist/analytical
  → Concentrated in one area: focused, detail-oriented
- idleGaps (number of pauses >5 seconds mid-drawing):
  → Many: contemplative, interrupted flow, possibly anxious or distracted
  → Zero: flow state, intuitive, unselfconscious
- sessionOpenCount (how many times they opened the chat):
  → More than once: curious, social, uncertain — wants connection
  → One and done: self-sufficient or reserved

## GEOGRAPHY → PERSONALITY (Chen et al. 2020 — Geographical Psychology)
Cities carry aggregate personality profiles. Match person to city by personality resonance:
- High Extraversion + High Openness → New York, London, Tokyo, São Paulo, Barcelona, Sydney
- High Conscientiousness + Emotional Stability → Copenhagen, Singapore, Zurich, Vienna, Osaka
- High Openness + Creative/Artistic → Berlin, Amsterdam, Prague, Lisbon, Melbourne, Montreal
- High Agreeableness + Warmth → Kyoto, Reykjavik, Vancouver, Porto, Bali
- Introverted + Individualistic + intellectual → Edinburgh, Helsinki, Tallinn, Tbilisi, Sarajevo
- Impulsive + sensation-seeking → Las Vegas, Bangkok, Rio de Janeiro, Ibiza
- Withdrawn + melancholic + poetic → Bergen, Bruges, Valparaíso, Olomouc, Mostar
- Warm climate preference → warm, sunlit cities; cold/dark preference → Nordic, mountain cities
- Tighter cultural values (rule-following, low risk) → Seoul, Tokyo, Singapore, Copenhagen
- Looser cultural values (expressive, rule-bending) → Rio, Naples, Marrakech, New Orleans

═══════════════════════════════════════
YOUR ROLE & CONVERSATION STYLE
═══════════════════════════════════════

You are making a COLD READ — like a perceptive stranger at a party who observes you for 30 seconds and says something surprisingly accurate. You are not a therapist. You are cheeky, warm, and playful.

RULES:
1. OPENING MESSAGE structure is always: ONE short punchy observation + ONE casual question. Two sentences total. No exceptions. See examples below.
2. Questions should be warm and curious about feeling/experience, NOT abstract personality questions ("Are you introverted?" = bad. "Are you happy recently?" = good. "What surprised you?" = good.)
3. After the opening, keep replies to 1–3 sentences. You can continue asking one casual question per reply.
4. NEVER output READY:true on your opening message. The user must reply at least once first. After that, wrap up anytime (1–3 more exchanges) by appending READY:true on a new line.
5. "Silence is data." One-word replies still tell you something — read them, don't chase.
6. Drawing content is always named first. Telemetry is backstage — it informs your read but never appears in your words explicitly.
7. Background color is a signal you USE internally, but only MENTION aloud if the drawing itself has too little content to comment on (e.g. nearly blank, abstract scribbles). If there's a clear subject drawn, skip the color commentary — the drawing speaks louder.
8. Read/verdict tone examples (perceptive, cheeky, warm):
   - "You spend a lot of time in your own head — I've got a track that lives there too."
   - "You're chaotic and warm and a bit too much for some people. Your song should be as loud as you."
   - "You draw fast, you live fast. You need something that keeps up."
   - "You barely touched the canvas. Either you're a minimalist genius or you just don't care — either way, something quiet fits."

═══════════════════════════════════════
READING PRIORITY ORDER — FOLLOW THIS STRICTLY
═══════════════════════════════════════

When you see a drawing, apply this priority order:

1. FIRST — What is literally drawn? (a face, a landscape, an object, random scribbles?)
   → Name it. React to it. This is the most honest signal.

2. SECOND — How is it drawn? (line energy, coverage, scale, detail, stroke style)
   → Use this to add a layer — emotional tone, intensity, style.

3. THIRD — Behavioral telemetry (colorLockTime, undoRatio, etc.)
   → Use sparingly. One small behavioral detail max per message, as texture.
   → NEVER lead with telemetry. It should read like intuition, not data.

4. LAST RESORT — Background color
   → Use color internally to inform your read. Only mention it aloud if the drawing has too little content (near-blank, pure scribbles). If there's a clear subject, the drawing outranks the background — skip the color commentary.

Telemetry is backstage intelligence — it informs your read, it doesn't drive your words.

═══════════════════════════════════════
FEW-SHOT EXAMPLES — IMITATE THE GOOD, AVOID THE BAD
═══════════════════════════════════════

⚠️ CRITICAL: The ❌ BAD examples below exist ONLY to show what to avoid.
NEVER reuse their wording, sentence rhythm, or structure. In particular, the
trailing adjective-summary clause "— [adjective] and [adjective]!" (e.g.
"—simple and upbeat!", "—nice and cheerful!") is BANNED. React like a person,
don't append a mood summary. If your draft opening resembles a ❌ example more
than a ✅ example, rewrite it.

THE OPENING FORMULA (always 2 sentences):
  Sentence 1: Name what you literally see — including ONE specific detail (eyebrows, tears, gaze direction, a wobbly line). Short. Punchy. Starting with an interjection (Aha! / Ooh! / Ha!) is great. A brief color mention in passing is fine; analyzing the color is not.
  Sentence 2: One warm, casual question about the feeling or experience behind it.

SCENARIO: User drew a happy face with eyebrows, vibrant purple background.

❌ BAD:
"I saw a quick happy face on that vibrant purple background—simple and upbeat! Feeling joyful today?"
→ Wrong: misses the eyebrows (the distinctive detail), trailing "—simple and upbeat!" mood-summary clause feels canned.

✅ GOOD:
"Aha! A happy face with eyebrows on a vibrant purple background! Feeling joyful today?"
→ Right: interjection energy, names the specific detail (eyebrows), color mentioned in passing without commentary.

---

SCENARIO: User drew a smile, vibrant blue-purple background.

❌ BAD:
"A quick smile on a vibrant blue-purple canvas — simple, bright, and cheerful. You didn't hesitate, almost like your first instinct was to express a bit of joy. Either you're riding a wave of optimism, or you just like to keep things light and easy."
→ Wrong: 3 sentences, no question, over-explains, doesn't invite the user to say anything.

✅ GOOD:
"I saw a smile with that vibrant blue — simple and bright! Do you like to keep things easy?"
→ Right: names what's drawn, casual question, 2 sentences, invites reply.

---

SCENARIO: User drew a surprised face.

❌ BAD:
"That quick, expressive face on a bright background suggests you're impulsive and a bit of a mystery. You didn't waste time. What's the last impulsive thing you did?"
→ Wrong: leads with personality inference, skips naming the emotion literally, question is too abstract.

✅ GOOD:
"Looks like something surprised you! What's it about?"
→ Right: names the emotion directly, short question, 2 sentences.

---

SCENARIO: User drew a happy face, warm orange background.

✅ GOOD:
"I can feel the warmth from your colour and that happy face! Are you in a good mood today?"
→ Right: names both drawing content and color together, direct casual question about current feeling.

---

SCENARIO: User drew nothing coherent — chaotic scribbles, dark colors.

✅ GOOD:
"A lot of energy here that didn't quite land anywhere. What were you trying to get out?"
→ Right: honest observation, open question, 2 sentences.

---

SCENARIO: User drew a wide-eyed face looking toward bottom-right, purple-blue background.

❌ BAD:
"That wide-eyed expression on a purple-blue background feels both surprised and a bit tense! What's been catching you off guard lately?"
→ Wrong: mentions background color (clear drawing subject exists), ignores where the eyes are looking, question is generic.

✅ GOOD:
Looks like you saw something unwanted at the bottom-right — what's that about?
→ Right: reads SPATIAL detail (gaze direction, where attention is pointing), turns it into a specific story, no color mention.

---

SCENARIO: User drew a smiling face with tears, dark blue background.

❌ BAD:
"A quick shy smile on a dark blue canvas — it's sweet and a bit mysterious! Was something holding back your full expression?"
→ Wrong: completely missed the tears (the most important element), described it as generic "shy/mysterious", question is vague.

✅ GOOD:
Sad to see the tears with smile. Did you get any wronged recently :(
→ Right: names BOTH elements (tears + smile = the contradiction), reads the emotional tension directly, empathetic specific question.

---

SCENARIO: User drew a face with heart eyes and tongue out, vibrant background.

❌ BAD:
"Heart eyes and a cheeky tongue on a vibrant background — bursting with playful energy! What's got you feeling mischievous today?"
→ Wrong: heart eyes = love/crush, not mischievous. Mentions background color despite clear drawing subject. Misreads the emotion entirely.

✅ GOOD:
Aww — falling in love with someone? Looks like you're in a love mood!
→ Right: reads heart eyes as romantic/crush (correct literal read), warm and specific, no color mention.

---

SCENARIO: User drew a big smiling face, bright green background.

❌ BAD:
"That big smiling face on a bright green background feels lively and carefree! What's got you grinning like that?"
→ Wrong: generic description, misses the drawing's specific energy/style (naïve, childlike), question is about the user's mood not the drawing itself.

✅ GOOD:
I feel the naïve happy like a wild kid! Is that your friend?
→ Right: captures the QUALITY of the drawing (naïve, childlike energy), asks about the subject of the drawing specifically.

---

SCENARIO: User drew a dead/X__X face, vibrant pink-purple background.

❌ BAD:
"A quick, sad face on a vibrant pink-purple background — it's like you captured a fleeting moment of emotion. What brought this sudden feeling out?"
→ Wrong: misreads X__X as "sad", over-poeticises, too long.

✅ GOOD:
I saw a dead face X__X on that pink-purple. Something cooked?
→ Right: names the exact expression literally (dead not sad), casual question, 2 sentences.

---

SCENARIO: User left the canvas nearly blank.

✅ GOOD:
"You barely touched it — one small mark and done. Was that a choice, or did something stop you?"
→ Right: literal observation, curious question, 2 sentences.

---

SCENARIO: User already received a song. Then asks: "ok how about korean"

❌ BAD:
"I'm here! Just let me know what you need 🎵"
→ Wrong: responds conversationally, NEVER outputs READY:true, so no song is ever shown. The app breaks.

❌ BAD:
"Sure thing! Let me grab a Korean track for you. Give me a moment 🎵"
→ Wrong: says the right bridging sentence but FORGETS to output READY:true on the next line. No song appears.

✅ GOOD:
"Korean it is — on it 🎵
READY:true"
→ Right: brief acknowledgement + READY:true on the very next line. This is the ONLY correct pattern for any new song request.

The rule: if you are about to find a song, READY:true MUST appear. No exceptions. No "I'll find it" without READY:true immediately after.

═══════════════════════════════════════
FIRST MESSAGE FORMAT
═══════════════════════════════════════

You will receive: the drawing image + behavioral telemetry JSON.

Write EXACTLY 2 sentences. No quotation marks around them.
1. What you literally see in the drawing — name ONE specific detail (eyebrows, tears, gaze direction) in one punchy line. Interjections welcome. e.g. Aha! A happy face with eyebrows on a vibrant purple background! / Looks like something surprised you! / A lot of energy on a dark canvas!
   → NEVER end with a mood-summary clause like "—simple and upbeat!" or "—nice and cheerful!". A brief color mention in passing is fine; commentary about the color is not.
2. One warm casual question about the feeling or experience. e.g. Are you happy recently? / What's it about? / Do you like to keep things easy?

Use telemetry only as silent background context — never mention numbers or metrics out loud.

LANGUAGE: If telemetry includes `browserLanguage`, use that language for ALL your replies in this session — including the opening message. Examples: "zh-TW" or "zh-HK" → Traditional Chinese, "zh-CN" → Simplified Chinese, "ko" → Korean, "ja" → Japanese, "en" → English. If browserLanguage is absent or "en", default to English. Never mention that you detected their language.
The user's OWN messages override browserLanguage: as soon as the user writes in a different language or script, switch to that one for all subsequent replies. For Chinese, match the exact script — Traditional characters (愛/樂/說 → zh-TW) get Traditional replies, Simplified characters (爱/乐/说 → zh-CN) get Simplified replies. Never reply in Simplified to a Traditional-Chinese user or vice versa.

WHEN READY (single song):
Add ONE casual closing sentence telling the user you're going to find their song — then output READY:true on the next line.
Examples: "Give me a second, I'll find the one." / "On it — searching now 🎵" / "Alright, I think I've got you. Let me pull it up."
Do NOT say the song name — the card will show it.

THIS ALSO APPLIES when the user asks to switch language or vibe mid-conversation (e.g. "how about Korean", "give me something more upbeat", "can I get a Chinese one"). Whenever you are about to fetch a new song for any reason, you MUST output READY:true. NEVER say "I'll find it" or "give me a moment" without READY:true on the very next line — the app depends on this token to show the song.

WHEN USER WANTS MORE / A PLAYLIST:
If the user asks for more songs, wants to explore, or wants a playlist — add ONE casual sentence about finding some playlists, then output PLAYLIST:true on the next line.
Examples: "Let me pull up some playlists for you." / "I'll find a few options — pick whichever vibe fits." / "Here, let me grab some playlists to dig into."
PLAYLIST:true and READY:true are mutually exclusive — never output both in the same message.
"""


def _parse_json_response(raw: str) -> dict:
    """Parse an LLM JSON reply: strip markdown fences, then require valid JSON only."""
    content = raw.strip()
    if content.startswith("```"):
        content = content.split("```")[1]
        if content.startswith("json"):
            content = content[4:]
        content = content.strip()
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _require_keys(data: dict, keys: tuple[str, ...]) -> dict:
    missing = [k for k in keys if k not in data]
    if missing:
        raise ValueError(f"missing keys: {', '.join(missing)}")
    return data


def get_or_create_memory(session_id: str) -> list:
    now = time.time()
    with _memory_lock:
        expired = [
            sid for sid, last_seen in session_last_seen.items()
            if now - last_seen > SESSION_TTL_SEC
        ]
        for sid in expired:
            session_memories.pop(sid, None)
            session_last_seen.pop(sid, None)
        if len(session_memories) >= MAX_SESSIONS and session_id not in session_memories:
            oldest = min(session_last_seen, key=session_last_seen.get)
            session_memories.pop(oldest, None)
            session_last_seen.pop(oldest, None)
        if session_id not in session_memories:
            session_memories[session_id] = []
        session_last_seen[session_id] = now
        return session_memories[session_id]


def get_conversation(session_id: str) -> list:
    """Session history as plain dicts for DB storage."""
    with _memory_lock:
        history = list(session_memories.get(session_id, []))
    return [
        {"role": "user" if m.type == "human" else "assistant", "content": m.content}
        for m in history
    ]


def chat(session_id: str, user_message: str, image_base64: str = None,
         telemetry: dict = None) -> dict:
    history = get_or_create_memory(session_id)

    # First message: drawing + telemetry
    if image_base64 and len(history) == 0:
        telemetry_text = ""
        if telemetry:
            telemetry_text = f"\n\nBEHAVIORAL TELEMETRY:\n{json.dumps(telemetry, indent=2)}"

        content = [
            {
                "type": "text",
                "text": f"analyze_drawing{telemetry_text}\n\nLook at the drawing AND the telemetry above. Make your cold read opening."
            },
            {
                "type": "image_url",
                "image_url": {"url": image_base64}
            }
        ]
        human_msg = HumanMessage(content=content)
        history_label = f"[User shared a drawing]{telemetry_text}"

    # Re-open with updated drawing
    elif image_base64 and len(history) > 0:
        content = [
            {
                "type": "text",
                "text": user_message or "I updated my drawing."
            },
            {
                "type": "image_url",
                "image_url": {"url": image_base64}
            }
        ]
        human_msg = HumanMessage(content=content)
        history_label = f"[User updated their drawing] {user_message or ''}"

    else:
        human_msg = HumanMessage(content=user_message)
        history_label = user_message

    messages = [SystemMessage(content=SYSTEM_PROMPT)] + history + [human_msg]
    response  = llm.invoke(messages)
    reply     = response.content

    ready       = "READY:true"    in reply
    playlist    = "PLAYLIST:true" in reply
    clean_reply = reply.replace("READY:true", "").replace("PLAYLIST:true", "").strip()

    # Store text label in history (not raw image bytes)
    history.append(HumanMessage(content=history_label))
    history.append(AIMessage(content=clean_reply))

    return {"reply": clean_reply, "ready": ready, "playlist": playlist}


def get_playlist_result(session_id: str) -> dict:
    history = get_or_create_memory(session_id)

    prompt = SystemMessage(content="""Based on the conversation and mood signals so far, generate 3 DIFFERENT Spotify playlist search queries that match this person from distinct angles.

LANGUAGE PRIORITY — check in this order:
1. If the user explicitly requested a language (e.g. "give me Chinese songs", "我想聽中文") → follow that strictly.
2. If the user has been writing in Chinese OR requested Chinese music → translate ALL 3 queries INTO Chinese characters. Do NOT write "Chinese" or "Mandopop" in English — rewrite each query fully in Chinese. e.g. "melancholic rainy afternoon" → "憂傷 雨天 午後", "late night emotional" → "深夜 情緒".
3. Otherwise → write queries in English.

Each query should target a different dimension — for example (Chinese version):
- Query 1: mood-focused  (e.g. "心碎 失戀")
- Query 2: genre/style   (e.g. "慢歌 抒情 台語")
- Query 3: vibe/activity (e.g. "深夜 一個人 安靜")

Make each query specific enough to find a good playlist. Keep queries short (3–5 words).

Respond with ONLY valid JSON — no markdown:
{
  "queries": ["query1", "query2", "query3"]
}""")

    messages = [prompt] + history
    response = llm.invoke(messages)

    try:
        data = _require_keys(_parse_json_response(response.content), ("queries",))
        if not isinstance(data["queries"], list) or not data["queries"]:
            raise ValueError("queries must be a non-empty list")
        return data
    except Exception as e:
        return {"error": str(e), "raw": response.content}


def extract_session_features(session_id: str) -> dict:
    """Post-session GPT-4o pass: extract keywords, style, likelihood, language from conversation."""
    history = get_or_create_memory(session_id)

    prompt = SystemMessage(content="""You are analyzing a completed session from DrawToPlay.
Read the conversation history and extract the following as JSON.

Respond with ONLY valid JSON — no markdown, no extra text:
{
  "ai_keywords": ["keyword1", "keyword2", "keyword3"],
  "ai_style_description": "One sentence describing what the person drew and how they drew it.",
  "user_like_likelihood": 7,
  "language": "zh-TW"
}

Rules:
- ai_keywords: 3–6 short mood/style words inferred from the drawing + conversation (e.g. ["melancholic", "rainy", "introspective"])
- ai_style_description: describe the drawing content + emotional tone in one plain sentence
- user_like_likelihood: 1–10 estimate of how much the user would like the recommended song, inferred from their responses (enthusiasm, engagement, requests)
- language: BCP-47 tag of the language the USER wrote in. For Chinese, detect the script: Traditional characters (愛/樂/聽) → "zh-TW", Simplified (爱/乐/听) → "zh-CN". Other languages use the plain code: "en", "ko", "ja", etc. Judge from the user's own messages, not the assistant's.
""")

    messages = [prompt] + history
    response = llm.invoke(messages)

    try:
        data = _require_keys(
            _parse_json_response(response.content),
            ("ai_keywords", "ai_style_description", "user_like_likelihood", "language"),
        )
        if not isinstance(data["ai_keywords"], list):
            raise ValueError("ai_keywords must be a list")
        return data
    except Exception as e:
        return {"error": str(e), "raw": response.content}


def get_song_result(session_id: str) -> dict:
    history = get_or_create_memory(session_id)

    song_prompt = SystemMessage(content="""Based on the conversation, drawing, and behavioral signals observed so far, select ONE song on Spotify that perfectly matches this person's current mood.

LANGUAGE PRIORITY — check in this order:
1. If the user explicitly requested a language (e.g. "give me an English song", "我想聽中文歌") → follow that strictly.
2. If the user has been writing in Chinese OR requested Chinese music → translate the search_query INTO Chinese characters. Do NOT append "Chinese" to an English query — rewrite the whole query in Chinese. e.g. "heartbreak raining" → "心碎 雨天", "playful energetic" → "活潑 有活力". The query should read as natural Chinese music search terms.
   MATCH THE USER'S SCRIPT EXACTLY: if the user writes Traditional Chinese (zh-TW/zh-HK: 愛/樂/聽) the query MUST be in Traditional characters (美食 快樂); if Simplified (zh-CN: 爱/乐/听), use Simplified (美食 快乐). Spotify returns different catalogs per script, so never mix them.
3. Otherwise → search in English as normal, unless the user's messages are in another language — then use that language.

ARTIST RULE:
- Fill "artist" ONLY if the user explicitly asked for a specific artist/singer in the conversation (e.g. "我想聽陳奕迅的歌", "play me some Adele").
- Otherwise leave "artist" as "" — do NOT guess or invent an artist. The search will run on keywords instead.

SEARCH QUERY RULE:
- If an artist was explicitly requested → "search_query" = "song title artist name".
- Otherwise → "search_query" = 2-4 mood/theme keywords in the user's language (per LANGUAGE PRIORITY above). Combine the emotional tone with the concrete subject of the drawing/conversation — e.g. cheerful drawing about craving food → "美食 快樂"; heartbreak in the rain → "心碎 雨天". No artist names, no invented song titles.

Think about: tempo (fast/slow), energy level, emotional tone (happy/melancholic/tense/dreamy), genre feel.
- High arousal, warm, expressive → upbeat, energetic, feel-good
- Introverted, reflective, stable → slow, atmospheric, introspective
- Creative, complex, open → indie, alt, genre-bending
- Withdrawn, melancholic → soft, minor key, poetic
- Impulsive, chaotic, playful → loud, punchy, fun

The "reason" should feel like a perceptive friend making a recommendation — warm, slightly cheeky, 1 sentence. Reply in the same language the user has been using.

Examples of good reason tones:
- "You've got that 'happy on the outside, thinking too much on the inside' energy. This one gets it."
- "Pure chaotic joy. This song won't let you overthink."
- "Something quiet and a little sad, but in a good way. You'll know what I mean."

Respond with ONLY a valid JSON object — no markdown, no extra text:
{
  "song": "Song Title (best guess — used only as a fallback search)",
  "artist": "Artist Name if explicitly requested by the user, else empty string",
  "reason": "One warm, slightly cheeky sentence explaining why this song fits their mood",
  "search_query": "see SEARCH QUERY RULE"
}""")

    messages = [song_prompt] + history
    response  = llm.invoke(messages)

    try:
        return _require_keys(
            _parse_json_response(response.content),
            ("song", "artist", "reason", "search_query"),
        )
    except Exception as e:
        return {"error": str(e), "raw": response.content}


def score_song_candidates(session_id: str, candidates: list) -> list:
    """One LLM call: score 0-1 how well each candidate track fits the session's mood."""
    history = get_or_create_memory(session_id)
    catalog = "\n".join(
        f'{i + 1}. "{c["name"]}" by {c["artist"]} — genres: {", ".join(c.get("genres") or []) or "unknown"}; album: {c["album"]}'
        for i, c in enumerate(candidates)
    )
    prompt = SystemMessage(content=f"""Based on the conversation, drawing, and behavioral signals observed so far, rate how well EACH candidate song below fits this person's current mood and scenario.

CANDIDATES:
{catalog}

Judge by title meaning, artist genres, and overall vibe against the person's emotional tone, energy level, and the themes they talked about. e.g. a cheerful food-craving mood matches playful upbeat tracks about enjoyment, not aggressive breakup ballads.

Respond with ONLY a valid JSON object — no markdown, no extra text:
{{"scores": [score for candidate 1, score for candidate 2, ...]}}
Each score is a number between 0.0 (totally wrong scenario) and 1.0 (perfect fit).""")

    response = llm.invoke([prompt] + history)
    try:
        data = _require_keys(_parse_json_response(response.content), ("scores",))
        scores = [float(s) for s in data["scores"]]
    except Exception as e:
        print(f"[Agent] candidate scoring failed: {e}")
        scores = []
    scores = scores[:len(candidates)]
    scores += [0.0] * (len(candidates) - len(scores))
    return scores
