# Agents package for MiniDevAgent
#
# Architecture:
#   PlannerAgent    → classifies questions, decomposes into subtasks
#   AnswerAgent     → synthesizes final answer from evidence
#
# The default multi-agent runtime builds its roles in src/runtime/multiagent.py;
# these legacy classes are only used by the explicit ``legacy`` engine.

from .answer_agent import AnswerAgent
from .planner_agent import PlannerAgent

__all__ = [
    "AnswerAgent",
    "PlannerAgent",
]
