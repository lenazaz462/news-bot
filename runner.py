import subprocess
import sys
import time

p_news = subprocess.Popen([sys.executable, "main.py"])
p_study = subprocess.Popen([sys.executable, "study_bot.py"])

while True:
    if p_news.poll() is not None:
        print("Restarting main.py...")
        p_news = subprocess.Popen([sys.executable, "main.py"])
    if p_study.poll() is not None:
        print("Restarting study_bot.py...")
        p_study = subprocess.Popen([sys.executable, "study_bot.py"])
    time.sleep(10)
