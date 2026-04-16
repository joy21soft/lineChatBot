import imageio_ffmpeg
import subprocess
import os
from mutagen.mp4 import MP4

def test():
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    input_file = "test_audio.m4a" # This is the raw AAC we generated
    output_file = "test_audio_muxed.m4a"
    
    if os.path.exists(output_file):
        os.remove(output_file)
        
    # Mux AAC into M4A container
    subprocess.run([exe, "-y", "-i", input_file, "-c:a", "copy", output_file], check=True)
    
    print("Muxed to", output_file)
    audio = MP4(output_file)
    print("MP4 length:", audio.info.length)

if __name__ == "__main__":
    test()
