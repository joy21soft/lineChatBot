import os
import re
import time
import io
import logging
import sqlite3
from functools import lru_cache
from urllib.parse import quote

from flask import Flask, request, abort, render_template, jsonify
from dotenv import load_dotenv
from jamo import h2j, j2hcj
import fugashi
import num2words

from linebot.v3 import WebhookHandler
from linebot.v3.messaging import MessagingApi
from linebot.v3.messaging.configuration import Configuration
from linebot.v3.messaging.api_client import ApiClient
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent
)
from linebot.v3.messaging.models import (
    TextMessage,
    ReplyMessageRequest,
    TemplateMessage,
    ButtonsTemplate,
    URIAction,
    AudioMessage,
    ImageMessage,
    ShowLoadingAnimationRequest
)
from openai import OpenAI
import random
import uuid
import subprocess
import imageio_ffmpeg
from mutagen.mp4 import MP4
import requests as http_requests
from PIL import Image, ImageDraw, ImageFont

# 환경 변수 로드

# 환경 변수 로드
load_dotenv()

# Flask 앱 초기화
app = Flask(__name__)

# 로깅 설정
logging.basicConfig(level=logging.INFO)

# 환경 변수에서 필요한 정보 가져오기
LINE_CHANNEL_ID = os.getenv('LINE_CHANNEL_ID')
LINE_CHANNEL_SECRET = os.getenv('LINE_CHANNEL_SECRET')
LINE_CHANNEL_ACCESS_TOKEN = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')

# 라인봇 API 및 핸들러 초기화
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
api_client = ApiClient(configuration=configuration)
line_bot_api = MessagingApi(api_client)
handler = WebhookHandler(channel_secret=LINE_CHANNEL_SECRET)

# OpenAI 클라이언트 초기화
client = OpenAI(api_key=OPENAI_API_KEY)

# 학습 데이터 로드
def load_dialogs():
    dialogs = []
    try:
        path = r"C:\Users\ways1\Downloads\LINE-TRANSLATOR-main\dialog1.txt"
        with open(path, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
            for i in range(0, len(lines), 3):
                if i + 2 < len(lines):
                    line_text: str = lines[i]
                    # "A: ", "B: " 접두어 제거
                    if line_text.startswith(("A: ", "B: ")):
                        line_text = line_text[3:]
                    
                    dialogs.append({
                        "sentence": line_text,
                        "pronunciation": lines[i+1].strip("()"),
                        "meaning": lines[i+2]
                    })
    except Exception as e:
        app.logger.error(f"Error loading dialogs: {e}")
    return dialogs

def load_verbs():
    verbs = []
    try:
        path = r"C:\Users\ways1\Downloads\LINE-TRANSLATOR-main\verb1.txt"
        with open(path, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
            for i in range(0, len(lines), 2):
                if i + 1 < len(lines):
                    verbs.append({
                        "word": lines[i],
                        "answer": lines[i+1]
                    })
    except Exception as e:
        app.logger.error(f"Error loading verbs: {e}")
    return verbs

# =====================================================================
# 사용자별 설정 DB (SQLite) - 통역/발음/음성 ON/OFF
# H2(Java 전용) 대신 Python 내장 SQLite 사용 (동일한 임베디드 파일 DB)
# =====================================================================

DB_PATH = os.path.join(os.path.dirname(__file__), "user_settings.db")

def init_db():
    """DB 초기화 - user_settings 테이블 생성"""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id      TEXT PRIMARY KEY,
                translation  INTEGER NOT NULL DEFAULT 1,
                pronunciation INTEGER NOT NULL DEFAULT 0,
                voice        INTEGER NOT NULL DEFAULT 0,
                updated_at   TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        # 기존 행 초기화 (통역은 ON, 발음/음성은 OFF)
        conn.execute("""
            UPDATE user_settings
            SET translation = 1, pronunciation = 0, voice = 0,
                updated_at = datetime('now','localtime')
        """)
        conn.commit()
    app.logger.info(f"DB 초기화 완료: {DB_PATH}")

def get_user_settings(user_id):
    """DB에서 사용자 설정 조회. 없으면 기본값(통역 ON, 발음/음성 OFF)으로 신규 생성."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO user_settings (user_id, translation, pronunciation, voice) VALUES (?, 1, 0, 0)",
                (user_id,)
            )
            conn.commit()
            return {"translation": True, "pronunciation": False, "voice": False}
        return {
            "translation":   bool(row["translation"]),
            "pronunciation": bool(row["pronunciation"]),
            "voice":         bool(row["voice"]),
        }

def set_user_setting(user_id, key, value):
    """DB에서 특정 설정 키 값을 업데이트."""
    allowed_keys = {"translation", "pronunciation", "voice"}
    if key not in allowed_keys:
        raise ValueError(f"Unknown setting key: {key}")
    with sqlite3.connect(DB_PATH) as conn:
        # 행이 없으면 먼저 생성
        conn.execute(
            "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,)
        )
        conn.execute(
            f"UPDATE user_settings SET {key} = ?, updated_at = datetime('now','localtime') "
            f"WHERE user_id = ?",
            (1 if value else 0, user_id)
        )
        conn.commit()

# 앱 시작 시 DB 초기화
with app.app_context():
    init_db()

DIALOG_DATA = load_dialogs()
VERB_DATA = load_verbs()
user_quiz_state = {} # user_id: {"correct_answer": int}

def japanese_to_korean_pronunciation(japanese_text):
    # 히라가나, 가타카나 매핑표 (기본)
    kana_map = {
        'あ': '아', 'い': '이', 'う': '우', 'え': '에', 'お': '오',
        'か': '카', 'き': '키', 'く': '쿠', 'け': '케', 'こ': '코',
        'が': '가', 'ぎ': '기', 'ぐ': '구', 'げ': '게', 'ご': '고',
        'さ': '사', 'し': '시', 'す': '스', 'せ': '세', 'そ': '소',
        'ざ': '자', 'じ': '지', 'ず': '즈', 'ぜ': '제', 'ぞ': '조',
        'た': '타', 'ち': '치', 'つ': '츠', 'て': '테', 'と': '토',
        'だ': '다', 'ぢ': '지', 'づ': '즈', 'で': '데', 'ど': '도',
        'な': '나', 'に': '니', 'ぬ': '누', 'ね': '네', 'の': '노',
        'は': '하', 'ひ': '히', 'ふ': '후', 'へ': '헤', 'ほ': '호',
        'ば': '바', 'び': '비', 'ぶ': '부', 'べ': '베', 'ぼ': '보',
        'ぱ': '파', 'ぴ': '피', 'ぷ': '푸', 'ぺ': '페', 'ぽ': '포',
        'ま': '마', 'み': '미', 'む': '무', 'め': '메', 'も': '모',
        'や': '야', 'ゆ': '유', 'よ': '요',
        'ら': '라', 'り': '리', 'る': '루', 'れ': '레', 'ろ': '로',
        'わ': '와', 'を': '오', 'ん': '응',
        'ア': '아', 'イ': '이', 'ウ': '우', 'エ': '에', 'オ': '오',
        'カ': '카', 'キ': '키', 'ク': '쿠', 'ケ': '케', 'コ': '코',
        'ガ': '가', 'ギ': '기', 'グ': '구', 'ゲ': '게', 'ゴ': '고',
        'サ': '사', 'シ': '시', 'ス': '스', 'セ': '세', 'ソ': '소',
        'ザ': '자', 'ジ': '지', 'ズ': '즈', 'ゼ': '제', 'ゾ': '조',
        'タ': '타', 'チ': '치', 'ツ': '츠', 'テ': '테', 'ト': '토',
        'ダ': '다', 'ヂ': '지', 'ヅ': '즈', 'デ': '데', 'ド': '도',
        'ナ': '나', 'ニ': '니', 'ヌ': '누', 'ネ': '네', 'ノ': '노',
        'ハ': '하', 'ヒ': '히', 'フ': '후', 'ヘ': '헤', 'ホ': '호',
        'バ': '바', 'ビ': '비', 'ブ': '부', 'ベ': '베', 'ボ': '보',
        'パ': '파', 'ピ': '피', 'プ': '푸', 'ペ': '페', 'ポ': '포',
        'マ': '마', 'ミ': '미', 'ム': '무', 'メ': '메', 'モ': '모',
        'ヤ': '야', 'ユ': '유', 'ヨ': '요',
        'ラ': '라', 'リ': '리', 'ル': '루', 'レ': '레', 'ロ': '로',
        'ワ': '와', 'ヲ': '오', 'ン': '응',
        'きゃ': '캬', 'きゅ': '큐', 'きょ': '쿄',
        'ぎゃ': '갸', 'ぎゅ': '규', 'ぎょ': '교',
        'しゃ': '샤', 'しゅ': '슈', 'しょ': '쇼',
        'じゃ': '자', 'じゅ': '주', 'じょ': '조',
        'ちゃ': '차', 'ちゅ': '추', 'ちょ': '초',
        'にゃ': '냐', 'にゅ': '뉴', 'にょ': '뇨',
        'ひゃ': '햐', 'ひゅ': '휴', 'ひょ': '효',
        'びゃ': '뱌', 'びゅ': '뷰', 'びょ': ' হিন্দুদের',
        'ぴゃ': '퍄', 'ぴゅ': '퓨', 'ぴょ': '표',
        'みゃ': '먀', 'みゅ': '뮤', 'みょ': '묘',
        'りゃ': '랴', 'りゅ': '류', 'りょ': '료',
        'キャ': '캬', 'キュ': '큐', 'キョ': '쿄',
        'ギャ': '갸', 'ギュ': '규', 'ギョ': '교',
        'シャ': '샤', 'シュ': '슈', 'ショ': '쇼',
        'ジャ': '자', 'ジュ': '주', 'ジョ': '조',
        'チャ': '차', 'チュ': '추', 'チョ': '초',
        'ニャ': '냐', 'ニュ': '뉴', 'ニョ': '뇨',
        'ヒャ': '햐', 'ヒュ': '휴', 'ヒョ': '효',
        'ビャ': '뱌', 'ビュ': '뷰', 'ビョ': '뵤',
        'ピャ': '퍄', 'ピュ': '퓨', 'ピョ': '표',
        'ミャ': '먀', 'ミュ': '뮤', 'ミョ': '묘',
        'リャ': '랴', 'リュ': '류', 'リョ': '료',
        'ー': '', 'っ': 'ㅅ', 'ッ': 'ㅅ' # 장음 생략, 촉음 받침 처리
    }
    
    # 예외 (기본 치환)
    exceptions = {
        'よくやったね': '요쿠얏타네'
    }

    # 연속된 숫자(Arabic)를 일본어 읽기로 변환 (예: 123 -> 百二十三)
    # fugashi가 한자를 가타카나로 바꿔주므로 한자 표기로 변경하는 것이 깔끔함
    def replace_number_with_words(match):
        num_str = match.group(0)
        try:
            return num2words.num2words(int(num_str), lang='ja')
        except:
            return num_str

    japanese_text = re.sub(r'\d+', replace_number_with_words, japanese_text)

    # fugashi(MeCab)와 unidic-lite를 사용하여 정확한 발음(Katakana) 추출
    tagger = fugashi.Tagger()
    
    kana_list = []
    for word in tagger(japanese_text):
        pron = getattr(word.feature, 'pron', None)
        if pron and str(pron) != "None" and str(pron) != "*":
            kana_list.append(str(pron))
        else:
            kana = getattr(word.feature, 'kana', None)
            if kana and str(kana) != "None" and str(kana) != "*":
                kana_list.append(str(kana))
            else:
                kana_list.append(word.surface)
    
    kana_text: str = "".join(kana_list)

    result: list[str] = []
    i = 0
    while i < len(kana_text):
        char = kana_text[i]
        
        # 촉음(っ/ッ) 처리 -> 뒤에 오는 글자의 초성에 따라 받침 결정
        if char == 'っ' or char == 'ッ':
            if i + 1 < len(kana_text):
                next_char = kana_text[i+1]
                # 요음 처리까지 감안하여 2글자/1글자 매칭 확인
                next_sound = ''
                if i + 2 < len(kana_text):
                    two_chars = kana_text[i+1] + kana_text[i+2]
                    if two_chars in kana_map:
                        next_sound = kana_map[two_chars]
                    elif next_char in kana_map:
                        next_sound = kana_map[next_char]
                elif next_char in kana_map:
                    next_sound = kana_map[next_char]
                
                # 다음 발음의 첫 글자(초성)에 따라 받침 결정 (간단한 룰)
                # 사, 시, 스, 세, 소, 자, 지... -> ㅅ 받침
                # 타, 치, 츠, 테, 토, 다, 지... -> ㅅ 받침
                # 카, 키, 쿠, 케, 코, 가, 기... -> ㄱ 받침
                # 파, 피, 푸, 페, 포, 바, 비... -> ㅂ 받침
                if next_sound:
                    first_korean_char = next_sound[0]
                    jamo_str = j2hcj(h2j(first_korean_char))
                    cho = jamo_str[0] if len(jamo_str) > 0 else ''
                    
                    if cho in ['ㅋ', 'ㄲ', 'ㄱ']:
                        result.append('ㄱ')
                    elif cho in ['ㅍ', 'ㅃ', 'ㅂ']:
                        result.append('ㅂ')
                    else: # ㅌ, ㄸ, ㄷ, ㅅ, ㅆ, ㅊ, ㅉ, ㅈ
                        result.append('ㅅ')
                else:
                    result.append('ㅅ') # 기본값
            else:
                 result.append('ㅅ') # 맨 끝에 올 경우
            i += 1
            continue

        # 작은 ャ, ュ, ョ, ゃ, ゅ, ょ 예외 처리 (앞 글자와 결합해야 하는데 사전(kana_map)에 없는 패턴 대비)
        # 하지만 이미 kana_map에 きゃ(캬) 등 2글자 조합이 다 들어있으므로, 2글자 매칭을 우선 확인합니다.

        # 2글자 매칭 (요음: きゃ, キャ 등)
        if i < len(kana_text) - 1:
            two_chars = kana_text[i] + kana_text[i+1]
            if two_chars in kana_map:
                char_korean = kana_map[two_chars]
                
                # 이전 글자가 촉음으로 인해 단독 자음(ㄱ, ㅂ, ㅅ) 형태라면 앞 글자의 받침으로 합치기
                if result and result[-1] in ['ㄱ', 'ㅂ', 'ㅅ']:
                    jong = result.pop()
                    if result:
                        prev_char = result[-1]
                        # 앞 글자에 받침 합성 (jamo 라이브러리 활용)
                        prev_jamo = j2hcj(h2j(prev_char))
                        if len(prev_jamo) == 2: # 초, 중성만 있는 상태에서 합침
                            # 한국어 유니코드 조립 (안전한 방식)
                            try:
                                cho_idx = ['ㄱ', 'ㄲ', 'ㄴ', 'ㄷ', 'ㄸ', 'ㄹ', 'ㅁ', 'ㅂ', 'ㅃ', 'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅉ', 'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ'].index(prev_jamo[0])
                                jung_idx = ['ㅏ', 'ㅐ', 'ㅑ', 'ㅒ', 'ㅓ', 'ㅔ', 'ㅕ', 'ㅖ', 'ㅗ', 'ㅘ', 'ㅙ', 'ㅚ', 'ㅛ', 'ㅜ', 'ㅝ', 'ㅞ', 'ㅟ', 'ㅠ', 'ㅡ', 'ㅢ', 'ㅣ'].index(prev_jamo[1])
                                jong_idx = ['', 'ㄱ', 'ㄲ', 'ㄳ', 'ㄴ', 'ㄵ', 'ㄶ', 'ㄷ', 'ㄹ', 'ㄺ', 'ㄻ', 'ㄼ', 'ㄽ', 'ㄾ', 'ㄿ', 'ㅀ', 'ㅁ', 'ㅂ', 'ㅄ', 'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ'].index(jong)
                                combined = chr(0xAC00 + (cho_idx * 21 * 28) + (jung_idx * 28) + jong_idx)
                                result[-1] = combined
                            except:
                                result.append(jong)
                        else:
                            result.append(jong)
                
                result.append(char_korean)
                i += 2
                continue
                
        # 1글자 매칭
        if char in kana_map:
            char_korean = kana_map[char]
            
            # 장음 기호 처리 앞 모음 연장. 장음은 한국어 표기법상 생략하므로 무시
            if result and result[-1] in ['ㄱ', 'ㅂ', 'ㅅ']:
                jong = result.pop()
                if result:
                    prev_char = result[-1]
                    prev_jamo = j2hcj(h2j(prev_char))
                    if len(prev_jamo) == 2:
                        try:
                            cho_idx = ['ㄱ', 'ㄲ', 'ㄴ', 'ㄷ', 'ㄸ', 'ㄹ', 'ㅁ', 'ㅂ', 'ㅃ', 'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅉ', 'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ'].index(prev_jamo[0])
                            jung_idx = ['ㅏ', 'ㅐ', 'ㅑ', 'ㅒ', 'ㅓ', 'ㅔ', 'ㅕ', 'ㅖ', 'ㅗ', 'ㅘ', 'ㅙ', 'ㅚ', 'ㅛ', 'ㅜ', 'ㅝ', 'ㅞ', 'ㅟ', 'ㅠ', 'ㅡ', 'ㅢ', 'ㅣ'].index(prev_jamo[1])
                            jong_idx = ['', 'ㄱ', 'ㄲ', 'ㄳ', 'ㄴ', 'ㄵ', 'ㄶ', 'ㄷ', 'ㄹ', 'ㄺ', 'ㄻ', 'ㄼ', 'ㄽ', 'ㄾ', 'ㄿ', 'ㅀ', 'ㅁ', 'ㅂ', 'ㅄ', 'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ'].index(jong)
                            combined = chr(0xAC00 + (cho_idx * 21 * 28) + (jung_idx * 28) + jong_idx)
                            result[-1] = combined
                        except:
                           result.append(jong)
                    else:
                        result.append(jong)

            result.append(char_korean)
            i += 1
        elif '一' <= char <= '龥':
            result.append(str(char))
            i += 1
        else:
            result.append(str(char))
            i += 1

    return "".join(result)

# 캐시 설정 (최대 1000개의 최근 번역 결과를 저장하여 속도 향상)

@lru_cache(maxsize=1000)
def get_translation_from_api(text, source_lang, target_lang):
    # 언어 방향에 따른 맞춤형 지침 설정
    if source_lang == '한국어':
       instructions = """
You are a professional translator.
Task: Translate Korean to Japanese.

Rules:
1. Output ONLY the natural Japanese translation of the input, preserving the EXACT same line breaks, blank lines, and indentation/spacing structure as the original input.
2. CRITICAL: Do NOT output any explanations, English text, phonetic pronunciations, or extra lines. Just the translated Japanese text.

Example Structure:
Input: 그래\n잘 했어
Output: よかった\nよくやったね
"""
       response = client.chat.completions.create(
           model="gpt-5.1-chat-latest",
           messages=[
               {"role": "system", "content": instructions.strip()},
               {"role": "user", "content": text}
           ]
       )
       translated_japanese = response.choices[0].message.content.strip()

       # 번역된 내용이 1줄을 초과하면 발음을 표시하지 않음
       if len(translated_japanese.splitlines()) > 3:
           return translated_japanese, None, None

       hangul_pronunciation = japanese_to_korean_pronunciation(translated_japanese)
       
       audio_target = translated_japanese if len(text.splitlines()) == 1 else None
       return translated_japanese, hangul_pronunciation, audio_target

    else:  # 일본어 -> 한국어
       is_long = len(text.splitlines()) > 1
       
       if is_long:
           instructions = """
You are a professional translator.
Task: Translate Japanese to Korean.

Rules:
1. Output ONLY the natural Korean translation of the input, preserving the EXACT same line breaks, blank lines, and indentation/spacing structure as the original input.
2. CRITICAL: Do NOT output any explanations, English text, phonetic pronunciations, or extra lines. Just the translated Korean text.
"""
           response = client.chat.completions.create(
               model="gpt-5.1-chat-latest",
               messages=[
                   {"role": "system", "content": instructions.strip()},
                   {"role": "user", "content": text}
               ]
           )
           return response.choices[0].message.content.strip(), None, None
       else:
           instructions = """
You are a professional translator.
Task: Translate Japanese to Korean.

Rules:
1. First, provide the natural Korean translation of the input, preserving the exact same line breaks and structure.
2. Then, provide the natural Japanese Katakana pronunciation of that Korean translation on the following line. Use accurate Japanese phonology to represent the pronunciation of the Korean text (e.g. '수고했어' -> 'スゴヘッソ', reflecting correct phonological rules).
3. Separate the Korean translation and Katakana pronunciation with the exact string "---" on its own line.
4. CRITICAL: Format your output EXACTLY as follows without any prefix or brackets:
Translation
---
Katakana Pronunciation
"""
           response = client.chat.completions.create(
               model="gpt-5.1-chat-latest",
               messages=[
                   {"role": "system", "content": instructions.strip()},
                   {"role": "user", "content": text}
               ]
           )
           content = response.choices[0].message.content.strip()
           parts = content.split('\n---\n')
           
           if len(parts) >= 2:
               translated_korean = parts[0].strip()
               katakana_pronunciation = parts[1].strip()
               audio_target = translated_korean if len(text.splitlines()) == 1 else None
               return translated_korean, katakana_pronunciation, audio_target
           else:
               return content, None, None

def get_ai_response(text, trigger_lang):
    """
    AI 설명 모드: 사용자의 질문에 대해 인공지능이 설명하고 번역을 제공함.
    trigger_lang: 'KR' (한국어 우선), 'JP' (일본어 우선)
    """
    if trigger_lang == 'KR':
        system_prompt = """
You are a helpful AI assistant. 
When the user asks a question (starting with a hashtag), provide a clear and concise explanation in Korean.
Immediately following the Korean explanation, provide a natural Japanese translation of that explanation.
Format:
Line 1+: Korean explanation
[Separator]
Line 1+: Japanese translation
Keep it concise and friendly.
"""
    else:
        system_prompt = """
You are a helpful AI assistant. 
When the user asks a question (starting with a hashtag), provide a clear and concise explanation in Japanese.
Immediately following the Japanese explanation, provide a natural Korean translation of that explanation.
Format:
Line 1+: Japanese explanation
[Separator]
Line 1+: Korean translation
Keep it concise and friendly.
"""

    response = client.chat.completions.create(
        model="gpt-5.1-chat-latest",
        messages=[
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": text}
        ]
    )
    return response.choices[0].message.content.strip()

def generate_tts_audio(text, voice="nova"):
    unique_id = uuid.uuid4().hex
    aac_filename = f"temp_{unique_id}.aac"
    m4a_filename = f"tts_{unique_id}.m4a"
    
    aac_filepath = os.path.join("static", aac_filename)
    m4a_filepath = os.path.join("static", m4a_filename)
    
    if not os.path.exists("static"):
        os.makedirs("static")
    
    response = client.audio.speech.create(
        model="tts-1",
        voice=voice,
        input=text,
        response_format="aac",
        speed=0.85
    )
    response.stream_to_file(aac_filepath)
    
    # aac 원시 스트림을 M4A 컨테이너로 래핑하여 LINE 지원 형식 맞춤
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([exe, "-y", "-i", aac_filepath, "-c:a", "copy", m4a_filepath], check=True)
    
    if os.path.exists(aac_filepath):
        try:
            os.remove(aac_filepath)
        except:
            pass
    
    try:
        audio = MP4(m4a_filepath)
        duration_ms = int(audio.info.length * 1000)
    except Exception:
        duration_ms = 3000 # 기본값 3초
        
    return m4a_filename, duration_ms

def get_jp_font(size):
    """일본어 전용 폰트 로드"""
    font_paths = [
        "C:/Windows/Fonts/meiryo.ttc",      # Windows Meiryo
        "C:/Windows/Fonts/YuGothM.ttc",      # Windows Yu Gothic
        "C:/Windows/Fonts/msgothic.ttc",     # Windows MS Gothic
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",  # Linux
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",  # Linux alt
    ]
    for path in font_paths:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()

def get_kr_font(size):
    """한국어 전용 폰트 로드"""
    font_paths = [
        "C:/Windows/Fonts/malgun.ttf",       # Windows Malgun Gothic (한국어)
        "C:/Windows/Fonts/malgunbd.ttf",     # Windows Malgun Gothic Bold
        "C:/Windows/Fonts/gulim.ttc",        # Windows Gulim
        "C:/Windows/Fonts/batang.ttc",       # Windows Batang
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",  # Linux
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",  # Linux alt
    ]
    for path in font_paths:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()

def generate_picture_card(korean_word):
    """한국어 단어를 받아 DALL-E 이미지 + 일본어/발음 합성 이미지 생성"""
    
    # 1단계: OpenAI로 일본어 번역 + 히라가나 읽기 가져오기
    trans_response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": "Translate the given Korean word to Japanese. Output EXACTLY two lines:\nLine 1: The Japanese word (use kanji if commonly written in kanji)\nLine 2: The hiragana reading\nNo other text, no punctuation, no explanation."},
            {"role": "user", "content": korean_word}
        ]
    )
    content = trans_response.choices[0].message.content.strip()
    lines = content.split('\n')
    japanese_word = lines[0].strip()
    hiragana = lines[1].strip() if len(lines) > 1 else japanese_word
    
    # 한글 발음 생성 (기존 함수 활용)
    korean_pron = japanese_to_korean_pronunciation(hiragana)
    
    app.logger.info(f"그림 카드 생성: {korean_word} → {japanese_word} ({hiragana}) [{korean_pron}]")
    
    # 2단계: DALL-E로 이미지 생성
    image_response = client.images.generate(
        model="dall-e-3",
        prompt=f"A cute, colorful, high-quality illustration of a {korean_word}. Clean and simple style, white or light solid background. IMPORTANT: The image must contain ABSOLUTELY NO text, NO letters, NO words, NO characters, NO writing, NO signs, NO labels, NO watermarks of any kind. Pure illustration only.",
        size="1024x1024",
        quality="standard",
        n=1
    )
    temp_url = image_response.data[0].url
    
    # 3단계: 이미지 다운로드
    img_data = http_requests.get(temp_url).content
    ai_image = Image.open(io.BytesIO(img_data)).convert("RGB")
    
    # 4단계: 텍스트 영역 추가하여 합성 이미지 생성
    text_area_height = 220
    combined_width = ai_image.width
    combined_height = ai_image.height + text_area_height
    combined = Image.new('RGB', (combined_width, combined_height), '#FFFFFF')
    combined.paste(ai_image, (0, 0))
    
    draw = ImageDraw.Draw(combined)
    
    # 폰트 로드 (일본어/한국어 별도 폰트)
    font_jp = get_jp_font(64)        # 일본어 (큰 글씨) - Meiryo
    font_pron = get_kr_font(48)      # 한글 발음 (중간 글씨) - Malgun Gothic
    
    # 일본어 표시 (한자 + 히라가나)
    if japanese_word != hiragana:
        jp_display = f"{japanese_word}（{hiragana}）"
    else:
        jp_display = japanese_word
    
    # 일본어 텍스트 중앙 정렬
    jp_bbox = draw.textbbox((0, 0), jp_display, font=font_jp)
    jp_text_width = jp_bbox[2] - jp_bbox[0]
    jp_x = (combined_width - jp_text_width) // 2
    jp_y = ai_image.height + 30
    draw.text((jp_x, jp_y), jp_display, fill='#1a1a2e', font=font_jp)
    
    # 한글 발음 중앙 정렬
    pron_display = f"({korean_pron})"
    pron_bbox = draw.textbbox((0, 0), pron_display, font=font_pron)
    pron_text_width = pron_bbox[2] - pron_bbox[0]
    pron_x = (combined_width - pron_text_width) // 2
    pron_y = jp_y + 80
    draw.text((pron_x, pron_y), pron_display, fill='#e94560', font=font_pron)
    
    # 구분선 추가
    line_y = ai_image.height + 10
    draw.line([(50, line_y), (combined_width - 50, line_y)], fill='#cccccc', width=2)
    
    # 5단계: 파일 저장 (단어 이름으로 저장)
    if not os.path.exists("static"):
        os.makedirs("static")
    
    filename = f"{korean_word}.png"
    filepath = os.path.join("static", filename)
    combined.save(filepath, "PNG", quality=95)
    
    return filename

def generate_picture_card_jp(japanese_word):
    """일본어 단어를 받아 DALL-E 이미지 + 한국어 번역 합성 이미지 생성"""
    
    # 1단계: OpenAI로 한국어 번역 가져오기
    trans_response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": "Translate the given Japanese word to Korean. Output EXACTLY one line:\nThe Korean translation of the word.\nNo other text, no punctuation, no explanation."},
            {"role": "user", "content": japanese_word}
        ]
    )
    korean_word = trans_response.choices[0].message.content.strip()
    
    # 히라가나 읽기 가져오기 (한자가 포함된 경우)
    has_kanji = bool(re.search(r'[\u4e00-\u9faf]', japanese_word))
    hiragana = japanese_word
    if has_kanji:
        reading_response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Output ONLY the hiragana reading of the given Japanese word. No other text."},
                {"role": "user", "content": japanese_word}
            ]
        )
        hiragana = reading_response.choices[0].message.content.strip()
    
    # 한글 발음 생성
    korean_pron = japanese_to_korean_pronunciation(hiragana)
    
    app.logger.info(f"그림 카드(JP) 생성: {japanese_word} ({hiragana}) → {korean_word} [{korean_pron}]")
    
    # 2단계: DALL-E로 이미지 생성
    image_response = client.images.generate(
        model="dall-e-3",
        prompt=f"A cute, colorful, high-quality illustration of a {korean_word}. Clean and simple style, white or light solid background. IMPORTANT: The image must contain ABSOLUTELY NO text, NO letters, NO words, NO characters, NO writing, NO signs, NO labels, NO watermarks of any kind. Pure illustration only.",
        size="1024x1024",
        quality="standard",
        n=1
    )
    temp_url = image_response.data[0].url
    
    # 3단계: 이미지 다운로드
    img_data = http_requests.get(temp_url).content
    ai_image = Image.open(io.BytesIO(img_data)).convert("RGB")
    
    # 4단계: 텍스트 영역 추가하여 합성 이미지 생성
    text_area_height = 280
    combined_width = ai_image.width
    combined_height = ai_image.height + text_area_height
    combined = Image.new('RGB', (combined_width, combined_height), '#FFFFFF')
    combined.paste(ai_image, (0, 0))
    
    draw = ImageDraw.Draw(combined)
    
    # 폰트 로드
    font_jp = get_jp_font(60)        # 일본어 (큰 글씨)
    font_kr = get_kr_font(56)        # 한국어 번역 (큰 글씨)
    font_pron = get_kr_font(40)      # 한글 발음 (작은 글씨)
    
    # 구분선
    line_y = ai_image.height + 10
    draw.line([(50, line_y), (combined_width - 50, line_y)], fill='#cccccc', width=2)
    
    # 일본어 원문 표시 (한자가 있으면 히라가나도 함께)
    if has_kanji and japanese_word != hiragana:
        jp_display = f"{japanese_word}（{hiragana}）"
    else:
        jp_display = japanese_word
    
    jp_bbox = draw.textbbox((0, 0), jp_display, font=font_jp)
    jp_text_width = jp_bbox[2] - jp_bbox[0]
    jp_x = (combined_width - jp_text_width) // 2
    jp_y = ai_image.height + 25
    draw.text((jp_x, jp_y), jp_display, fill='#1a1a2e', font=font_jp)
    
    # 한글 발음 표시
    pron_display = f"({korean_pron})"
    pron_bbox = draw.textbbox((0, 0), pron_display, font=font_pron)
    pron_text_width = pron_bbox[2] - pron_bbox[0]
    pron_x = (combined_width - pron_text_width) // 2
    pron_y = jp_y + 70
    draw.text((pron_x, pron_y), pron_display, fill='#888888', font=font_pron)
    
    # 한국어 번역 표시 (크게, 빨간색)
    kr_bbox = draw.textbbox((0, 0), korean_word, font=font_kr)
    kr_text_width = kr_bbox[2] - kr_bbox[0]
    kr_x = (combined_width - kr_text_width) // 2
    kr_y = pron_y + 55
    draw.text((kr_x, kr_y), korean_word, fill='#e94560', font=font_kr)
    
    # 5단계: 파일 저장 (일본어 단어 이름으로 저장)
    if not os.path.exists("static"):
        os.makedirs("static")
    
    filename = f"{japanese_word}.png"
    filepath = os.path.join("static", filename)
    combined.save(filepath, "PNG", quality=95)
    
    return filename

def translate_text(text, user_id):
    # 언어 감지 및 대상 언어 설정
    source_lang = detect_language(text)
    target_lang = "일본어" if source_lang == "한국어" else "한국어"
    
    # API 호출 (캐시 적용됨)
    translated_text, pron_text, audio_target = get_translation_from_api(text, source_lang, target_lang)
    
    settings = get_user_settings(user_id)
    if settings.get("pronunciation", False) and pron_text:
        display_text = f"{translated_text}\n{pron_text}"
    else:
        display_text = translated_text
        
    app.logger.info(f"번역 결과: {display_text}")
    return display_text, audio_target



def detect_language(text):
    # 한글과 일본어(히라가나/가타카나/한자) 글자 수 비교
    kr_count = len(re.findall(r"[\uac00-\ud7a3]", text))
    jp_count = len(re.findall(r"[\u3040-\u30ff\u4e00-\u9faf]", text))
    
    if kr_count >= jp_count and kr_count > 0:
        return '한국어'
    else:
        return '일본어'

@app.route("/callback", methods=['POST'])
def callback():
    # 라인 웹훅
    signature = request.headers.get('X-Line-Signature')
    body = request.get_data(as_text=True)
    app.logger.info(f"Request body: {body}")

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        app.logger.error("Invalid signature. Please check your LINE_CHANNEL_SECRET.")
        abort(400)

    return 'OK'

# 메시지 이벤트 핸들러 추가
@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    import unicodedata
    import re
    
    # 1. NFC 정규화 및 앞뒤 공백 제거
    user_input = unicodedata.normalize('NFC', event.message.text).strip()
    
    # 2. 중간에 있는 여러 칸의 공백(스페이스, 탭, 전각 스페이스 등)을 1칸으로 통일 (줄바꿈은 유지)
    user_input = re.sub(r'[ \t\u3000]+', ' ', user_input)
    
    # 3. 전각 # (＃) → 반각 # 변환
    user_input = user_input.replace('＃', '#')
    user_id = event.source.user_id

    # 실제 수신 문자열 hex 로그 (명령어 디버깅용)
    app.logger.info(f"Received message from {user_id}: {user_input!r}  hex={user_input.encode('utf-8').hex()}")

    # ===== 설정 on/off 명령어 처리 =====
    # 사용법 예: #발음 on / #はつおん off / #発音 on
    setting_commands = {
        # 발음 표시 (한국어 / 히라가나 / 한자)
        "#발음":    ("pronunciation", "発音表示 / 발음 표시"),
        "#はつおん": ("pronunciation", "発音表示 / 발음 표시"),
        "#発音":    ("pronunciation", "発音表示 / 발음 표시"),
        # 음성 기능 (한국어 / 히라가나 / 한자)
        "#음성":    ("voice", "音声機能 / 음성 기능"),
        "#おんせい": ("voice", "音声機能 / 음성 기능"),
        "#音声":    ("voice", "音声機能 / 음성 기능"),
        # 번역 기능 (한국어 / 히라가나 / 한자)
        "#통역":    ("translation", "通訳機能 / 통역 기능"),
        "#つうやく": ("translation", "通訳機能 / 통역 기능"),
        "#通訳":    ("translation", "通訳機能 / 통역 기능"),
    }
    for cmd, (key, label) in setting_commands.items():
        if user_input.startswith(cmd):
            arg = user_input[len(cmd):].strip().lower()
            settings = get_user_settings(user_id)
            if arg == "on":
                if settings[key]:
                    reply_text = f"{label}: 이미 ON ✅ / すでにONです"
                else:
                    set_user_setting(user_id, key, True)
                    reply_text = f"{label}: ON ✅"
            elif arg == "off":
                if not settings[key]:
                    reply_text = f"{label}: 이미 OFF ❌ / すでにOFFです"
                else:
                    set_user_setting(user_id, key, False)
                    reply_text = f"{label}: OFF ❌"
            else:
                # on/off 없이 명령어만 입력한 경우 현재 상태 표시
                status = "ON ✅" if settings[key] else "OFF ❌"
                reply_text = f"{label}: 현재 {status}\n사용법 / 使い方: {cmd} on / {cmd} off"
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply_text)]
            ))
            return

    # 인공지능 설명 모드 트리거 체크
    ai_triggers_kr = ["#인공지능"]
    ai_triggers_jp = ["#じんこうちのう", "#人工知能"]

    target_trigger_lang = None
    clean_input = user_input

    for trigger in ai_triggers_kr:
        if user_input.startswith(trigger):
            target_trigger_lang = 'KR'
            clean_input = user_input[len(trigger):].strip()
            break
    
    if not target_trigger_lang:
        for trigger in ai_triggers_jp:
            if user_input.startswith(trigger):
                target_trigger_lang = 'JP'
                clean_input = user_input[len(trigger):].strip()
                break

    if target_trigger_lang:
        # 질문이 비어있으면 기본 설명 요청
        if not clean_input:
            clean_input = "인공지능에 대해 설명해줘" if target_trigger_lang == 'KR' else "人工知能について説明して"
        
        try:
            ai_reply = get_ai_response(clean_input, target_trigger_lang)
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=ai_reply)]
            ))
        except Exception as e:
            app.logger.error(f"Error in AI mode: {e}")
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="인공지능 모드 처리 중 오류가 발생했습니다.")]
            ))
        return

    # 학습 모드 트리거 체크
    if user_input in ["#학습", "#がくしゅう", "#学習"]:
        if not DIALOG_DATA:
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="학습 데이터를 불러올 수 없습니다.")]
            ))
            return

        # 랜덤한 10개 중 하나 (데이터가 적으면 전체 중 하나)
        sample_size = min(10, len(DIALOG_DATA))
        candidates = random.sample(DIALOG_DATA, sample_size)
        target = random.choice(candidates)
        
        # 오답 2개 임의 선택
        all_pronunciations = [d["pronunciation"] for d in DIALOG_DATA if d["pronunciation"] != target["pronunciation"]]
        distractors = random.sample(all_pronunciations, 2)
        
        choices = [target["pronunciation"]] + distractors
        random.shuffle(choices)
        
        correct_idx = choices.index(target["pronunciation"]) + 1
        user_quiz_state[user_id] = {"correct_answer": correct_idx}
        
        reply_text = f"{target['sentence']}\n"
        for i, choice in enumerate(choices, 1):
            reply_text += f"{i}. ({choice})\n"
        
        line_bot_api.reply_message(ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[TextMessage(text=reply_text.strip())]
        ))
        return

    # 동사 퀴즈 트리거 체크
    if user_input == "#퀴즈":
        if not VERB_DATA:
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="퀴즈 데이터를 불러올 수 없습니다.")]
            ))
            return

        target = random.choice(VERB_DATA)
        
        # 오답 2개 임의 선택
        all_answers = [v["answer"] for v in VERB_DATA if v["answer"] != target["answer"]]
        distractors = random.sample(all_answers, 2)
        
        choices = [target["answer"]] + distractors
        random.shuffle(choices)
        
        correct_idx = choices.index(target["answer"]) + 1
        user_quiz_state[user_id] = {"correct_answer": correct_idx}
        
        reply_text = f"{target['word']}\n"
        for i, choice in enumerate(choices, 1):
            reply_text += f"{i}. {choice}\n"
        
        line_bot_api.reply_message(ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[TextMessage(text=reply_text.strip())]
        ))
        return

    # 퀴즈 정답 확인
    if user_id in user_quiz_state and user_input.isdigit():
        correct_answer = user_quiz_state[user_id]["correct_answer"]
        if int(user_input) == correct_answer:
            reply = "せいかい(正解) 정답!!"
        else:
            reply = "ごとう(誤答) 오답!!"
        
        # 퀴즈 상태 유지 또는 초기화 선택 가능 (여기서는 정답/오답 후 초기화)
        user_quiz_state.pop(user_id, None)
        
        line_bot_api.reply_message(ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[TextMessage(text=reply)]
        ))
        return

    # 그림 카드 기능
    if user_input.startswith("#그림"):
        word = user_input[3:].strip()
        if not word:
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="사용법: #그림 고양이\n단어를 입력해주세요!")]
            ))
            return
        
        try:
            # 캐시 확인: 이미 같은 단어의 이미지가 있으면 바로 전송
            cached_filename = f"{word}.png"
            cached_filepath = os.path.join("static", cached_filename)
            
            if os.path.exists(cached_filepath):
                app.logger.info(f"캐시된 이미지 사용: {cached_filename}")
                filename = cached_filename
            else:
                # 로딩 애니메이션 표시 (새로 생성할 때만)
                try:
                    line_bot_api.show_loading_animation(
                        ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=30)
                    )
                    app.logger.info("로딩 애니메이션 표시 성공")
                except Exception as loading_err:
                    app.logger.warning(f"로딩 애니메이션 표시 실패 (무시): {loading_err}")
                
                filename = generate_picture_card(word)
            
            image_url = f"{request.host_url}static/{quote(filename)}"
            if image_url.startswith("http://"):
                image_url = image_url.replace("http://", "https://", 1)
            
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[ImageMessage(
                    original_content_url=image_url,
                    preview_image_url=image_url
                )]
            ))
        except Exception as e:
            app.logger.error(f"그림 카드 생성 오류: {e}")
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="그림 생성 중 오류가 발생했어요. 😢")]
            ))
        return

    # 일본어 그림 카드 기능 (#図 / #はかる)
    jp_picture_triggers = ["#図", "#はかる"]
    jp_picture_word = None
    for trigger in jp_picture_triggers:
        if user_input.startswith(trigger):
            jp_picture_word = user_input[len(trigger):].strip()
            break
    
    if jp_picture_word is not None:
        if not jp_picture_word:
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="使い方: #図 くじら\n単語を入力してください！")]
            ))
            return
        
        try:
            # 캐시 확인: 이미 같은 단어의 이미지가 있으면 바로 전송
            cached_filename = f"{jp_picture_word}.png"
            cached_filepath = os.path.join("static", cached_filename)
            
            if os.path.exists(cached_filepath):
                app.logger.info(f"캐시된 이미지 사용(JP): {cached_filename}")
                filename = cached_filename
            else:
                # 로딩 애니메이션 표시 (새로 생성할 때만)
                try:
                    line_bot_api.show_loading_animation(
                        ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=30)
                    )
                except Exception as loading_err:
                    app.logger.warning(f"로딩 애니메이션 표시 실패 (무시): {loading_err}")
                
                filename = generate_picture_card_jp(jp_picture_word)
            
            image_url = f"{request.host_url}static/{quote(filename)}"
            if image_url.startswith("http://"):
                image_url = image_url.replace("http://", "https://", 1)
            
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[ImageMessage(
                    original_content_url=image_url,
                    preview_image_url=image_url
                )]
            ))
        except Exception as e:
            app.logger.error(f"그림 카드(JP) 생성 오류: {e}")
            line_bot_api.reply_message(ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text="画像生成中にエラーが発生しました。😢")]
            ))
        return

    if re.fullmatch(r'[a-zA-Z\s]+', user_input):  # 영어만 포함된 경우
        app.logger.info("Input is English only.")
        return

    # 예약 폼 플로우 체크
    if user_input == "#예약":
        buttons_template = ButtonsTemplate(
            text="어떤 플랜으로 예약하시겠어요?",
            actions=[
                URIAction(
                    label="베이직 예약하기",
                    uri="https://liff.line.me/2009473953-5Fzd6NXy?plan=basic"
                ),
                URIAction(
                    label="프리미엄 예약하기",
                    uri="https://liff.line.me/2009473953-5Fzd6NXy?plan=premium"
                )
            ]
        )
        template_message = TemplateMessage(
            alt_text="예약 안내", 
            template=buttons_template
        )
        line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[template_message]
            )
        )
        return

    # 사용자 설정 확인
    settings = get_user_settings(user_id)

    # 통역 기능이 OFF이면 번역하지 않음
    if not settings["translation"]:
        return

    # 번역 처리
    try:
        display_text, audio_target = translate_text(user_input, user_id)

        messages = [TextMessage(text=display_text)]
        
        # 음성 기능이 ON일 때만 TTS 생성
        if audio_target and settings["voice"]:
            try:
                # 음성 커스텀: 한국어 입력 -> 일본어 출력 (nova: 20대 여성), 일본어 입력 -> 한국어 출력 (onyx: 중저음 남성)
                detected_source = detect_language(user_input)
                voice_choice = "nova" if detected_source == "한국어" else "onyx"
                
                filename, duration_ms = generate_tts_audio(audio_target, voice=voice_choice)
                audio_url = f"{request.host_url}static/{filename}"
                if audio_url.startswith("http://"):
                    audio_url = audio_url.replace("http://", "https://", 1)
                
                messages.append(AudioMessage(
                    original_content_url=audio_url,
                    duration=duration_ms
                ))
            except Exception as e:
                app.logger.error(f"TTS 생성 중 오류: {e}")

        reply_message_request = ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=messages
        )
        line_bot_api.reply_message(reply_message_request)
    except Exception as e:
       # app.logger.error("Error during translation occurred.")  # Masked error log
        app.logger.exception(f"Error during translation occurred: {e}")
        reply_message_request = ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[
                TextMessage(text="번역 중 오류가 발생 했어요.")
            ]
        )
        line_bot_api.reply_message(reply_message_request)

@app.route("/liff")
def liff_reserve():
    return render_template("liff/reserve.html")

@app.route("/api/reservation", methods=["POST"])
def api_reservation():
    data = request.get_json()
    if not data:
        return jsonify({"message": "잘못된 요청입니다."}), 400

    id_token = data.get("idToken")
    plan = data.get("plan")

    if not id_token:
        return jsonify({"message": "유효하지 않은 사용자입니다."}), 401

    import urllib.request
    import urllib.parse
    import urllib.error
    import json

    verify_url = "https://api.line.me/oauth2/v2.1/verify"
    payload = {
        "id_token": id_token,
        "client_id": "2009473953"  # LINE Login 채널 ID
    }
    data_encoded = urllib.parse.urlencode(payload).encode('utf-8')
    req = urllib.request.Request(
        verify_url, 
        data=data_encoded, 
        headers={"Content-Type": "application/x-www-form-urlencoded"}
    )

    try:
        with urllib.request.urlopen(req) as response:
            verified = json.loads(response.read().decode('utf-8'))
            name = verified.get("name", "고객")
            
            # 여기서 DB 저장 처리 등을 할 수 있습니다.

            return jsonify({
                "message": f"{name}님의 {plan} 예약이 저장되었습니다."
            })
    except urllib.error.HTTPError as e:
        app.logger.error(f"LINE verify error: {e.read().decode('utf-8')}")
        return jsonify({"message": "유효하지 않은 사용자입니다."}), 401
    except Exception as e:
        app.logger.error(f"Error during reservation: {e}")
        return jsonify({"message": "서버 오류가 발생했습니다."}), 500

if __name__ == "__main__":
    app.run(debug=False)
