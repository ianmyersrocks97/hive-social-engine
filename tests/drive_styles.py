"""Render one real clip in one style, no database: python tests/drive_styles.py <clip.otio> <style> <out.mp4> [channel]"""
import sys
import time

from hive_core import config
from hive_render import styles

t = time.time()
styles.render(sys.argv[1], sys.argv[3], config("render_presets"), sys.argv[2], *sys.argv[4:5])
print(f"{sys.argv[2]}: {time.time() - t:.0f}s -> {sys.argv[3]}")
