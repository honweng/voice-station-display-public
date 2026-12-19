"""Candidate Assistant display engine, kept separate pending preview approval."""

from .engine import AnimationEngine, EXPRESSIONS, EXPRESSION_NAMES, THEME_LAYOUTS
from .events import LifecycleAdapter
from .loop import DisplayLoop
from .renderer import PillowRenderer, THEMES, WIDTH, HEIGHT

__all__ = ["AnimationEngine", "EXPRESSIONS", "EXPRESSION_NAMES", "THEME_LAYOUTS",
           "LifecycleAdapter", "DisplayLoop", "PillowRenderer", "THEMES", "WIDTH", "HEIGHT"]
