import os
import uuid
from openai import OpenAI
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

def test():
    filepath = "test_audio.m4a"
    response = client.audio.speech.create(
        model="tts-1",
        voice="nova",
        input="こんにちは",
        response_format="aac"
    )
    response.stream_to_file(filepath)
    print("Downloaded to", filepath)
    
    try:
        from mutagen.mp4 import MP4
        a = MP4(filepath)
        print("MP4 length:", a.info.length)
    except Exception as e:
        print("MP4 parse failed:", e)
        
    try:
        from mutagen.aac import AAC
        a = AAC(filepath)
        print("AAC length:", a.info.length)
    except Exception as e:
        print("AAC parse failed:", e)

if __name__ == "__main__":
    test()
