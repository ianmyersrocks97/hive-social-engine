"""Manim scene for the explainer style. Reads HIVE_DIAGRAM = {"title", "steps": [{"text", "t": ms}], "dur": s}."""
import json
import os
from pathlib import Path

from manim import DOWN, UP, Arrow, FadeIn, Restore, RoundedRectangle, Scene, Text, VGroup, config

D = json.loads(Path(os.environ["HIVE_DIAGRAM"]).read_text("utf-8"))
GREEN = "#4dff9a"
config.background_color = "#07110c"
config.frame_height = 7.6
config.frame_width = 10.8


def fit(t, w):
    return t.scale_to_fit_width(w) if t.width > w else t


class Diagram(Scene):
    def construct(self):
        title = fit(Text(D["title"], font="Consolas", weight="BOLD", font_size=44, color=GREEN), 9.8).to_edge(UP, buff=0.45)
        n = len(D["steps"])
        pitch = min(5.9 / n, 1.9)
        boxes = VGroup()
        for i, s in enumerate(D["steps"]):
            box = RoundedRectangle(width=8.4, height=pitch * 0.66, corner_radius=0.15, color=GREEN, fill_color="#10261a", fill_opacity=1)
            box.move_to([0, 2.35 - pitch * (i + 0.5), 0])
            boxes.add(VGroup(box, fit(Text(s["text"], font="Consolas", font_size=40), 7.8).move_to(box)))
        arrows = VGroup(*(Arrow(a.get_bottom(), b.get_top(), buff=0.03, color=GREEN, stroke_width=6) for a, b in zip(boxes, boxes[1:])))
        parts = [VGroup(b, *arrows[max(i - 1, 0):i]) for i, b in enumerate(boxes)]        # a box and the arrow that leads to it
        for part in parts:
            part.save_state()
            part.fade(0.8)                                  # the whole plan is there from the start; each step lights up when it is said
        self.play(FadeIn(title, shift=DOWN * 0.3), *(FadeIn(part) for part in parts), run_time=0.4)
        now = 0.4
        for part, s in zip(parts, D["steps"]):
            if (gap := s["t"] / 1000 - now) > 0.05:
                self.wait(gap)
                now += gap
            self.play(Restore(part), run_time=0.45)
            now += 0.45
        if D["dur"] - now > 0.05:
            self.wait(D["dur"] - now)
