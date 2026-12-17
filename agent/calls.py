"""Every way the engine calls Claude, in one place (the map behind `audax claude`).

Each ClaudeTask kind used in the code must be registered here; tests/test_calls.py enforces it, so the
map can't drift from what actually runs. All calls go through ClaudeGate to Claude Code in the
workspace, on the owner's subscription. Nothing here runs on Claude's own scheduled services.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Call:
    role: str  # Assistant | Director | Researcher | Manager | Senses | Builder | Tooling (docs/MODEL.md)
    purpose: str
    prompt: str  # prompt file(s) or where the instruction lives
    model: str  # settings.models.<key>, or a literal
    tools: str
    trigger: str


CALLS: dict[str, Call] = {
    "chat": Call("Assistant", "The conversation: one session, kept short by a window and a summary",
                 "prompts/chat.md + claude_md.md + policy, profile, the active goals", "models.chat",
                 "the profile, web search, web_read, github, mail (read), the chat's own tools (situation, book, question …)",
                 "each message from the owner"),
    "deliver": Call("Assistant", "Write one message the office has for the owner: findings, a reminder, a promise, a question",
                    "prompts/deliver.md + policy, profile, the latest messages", "models.chat", "office find and read",
                    "a delivery from the dispatcher, the calendar or a role"),
    "chat_summary": Call("Assistant", "Fold the conversation so far into the summary a new session starts from",
                         "prompts/chat_summary.md", "models.triage", "none (structured output)",
                         "the conversation has grown past its window and has been quiet a while"),
    "triage": Call("Director", "Value features and a factual brief per new event, in batches",
                   "prompts/triage.md", "models.triage", "none (structured output)", "new events from senses or research"),
    "dispatcher": Call("Manager", "Whether, when and how pending items reach the owner",
                       "prompts/dispatcher.md", "models.dispatcher", "none (structured output)", "every 10 min when the outbox changed"),
    "research": Call("Researcher", "Run a mission's search queries and return checked findings",
                     "prompts/research.md", "models.research", "web search, web_read", "per mission interval (1-4 days)"),
    "research_deep": Call("Researcher", "A wide sweep of a mission (about 20 queries), when planning asks for one",
                          "prompts/research.md (deep sweep)", "models.research", "web search, web_read",
                          "when Researcher's planning asks for one, daytime, 3 h apart"),
    "investigate": Call("Researcher", "Investigate an efterlysning: what it is called, earlier rounds, cycle, channels; choose watches",
                        "prompts/investigate.md", "models.research", "web search, web_read",
                        "a new efterlysning or miss; its window near; its watches quiet; the owner answered its question"),
    "check": Call("Manager", "Look up the deciding fact of an unclear finding (a date, open or not, how to sign up) before the desk decides",
                  "inline in agent/checks.py", "models.dispatcher", "web search, web_read",
                  "triage named a fact to check, or the desk chose 'check'; once per finding"),
    "researcher_plan": Call("Researcher", "Plan the search: maps, portfolios, leads, coverage, watched sources, missions",
                            "prompts/researcher.md", "models.research", "web search, web_read, memory (read)",
                            "the night sweep when due (weekly, an order, a thin portfolio, a quiet mission); when woken"),
    "page_extract": Call("Senses", "Pull new items out of a watched page's changed lines",
                         "inline in sources/pages.py", "models.triage", "none (structured output)", "a watched page changed"),
    "assistant_night": Call("Assistant", "Night pass: tidy the memory, working memory, conversation summary, book promises",
                            "prompts/assistant_night.md", "models.manager", "memory (read; edit own files)", "the night sweep, first step"),
    "director_understand": Call("Director", "Keep the picture of the owner current; steer missions and senses",
                                "prompts/director.md + director_understand.md", "models.director", "memory (read), web search, web_read, mail (read)",
                                "the night sweep (daily review, or reflection Mon/Wed/Sat); when woken by the owner's words"),
    "director_reflect": Call("Director", "Deep reflection: hidden assets, gaps, connections; checked ideas",
                             "prompts/director.md + director_reflect.md", "models.reflect (medium effort)", "web search, web_read, github, mail (read), memory (read)",
                             "the night sweep on Mon/Wed/Sat mornings"),
    "manager": Call("Manager", "UX review of the conversation; pacing, situation, style (policy.md), shelf",
                    "prompts/manager.md", "models.manager", "memory (read); its own files are written from its answer", "the night sweep, last step; when woken by the owner's words"),
    "person_view": Call("Director", "Write person.md, the story of the owner, from the beliefs and aims alone, each claim with its ids (agent/views.py)",
                        "agent/views.py (PERSON_PROMPT)", "models.director (low effort)", "none", "after Director's run, when a belief changed since it was written"),
    "outcome_grade": Call("Tooling", "Judge from the outside how the office's own contacts landed: useful, unclear, wrong, unwanted or silent, the reply and what the owner did (agent/outcomes.py)",
                          "agent/outcomes.py", "sonnet", "none", "the night sweep, for contacts three days old or more"),
    "migrate_views": Call("Tooling", "Split a role's texts into the claims they make and where each lives (records, views, a new belief), once per instance (agent/migrate_views.py)",
                          "agent/migrate_views.py (PROMPT)", "opus", "none", "python -m agent.migrate_views propose <role>, by hand"),
    "replay_grade": Call("Tooling", "Grade one replayed role run against a case's standard (agent/replay.py), after the code graders",
                         "agent/replay.py (the case's rubric)", "sonnet", "none",
                         "python -m agent.replay run, by hand, in a sandbox with its own database"),
    "audit": Call("Manager", "Read what the roles read at night and name what contradicts itself or has passed; each becomes a point for the text's owner",
                  "inline in agent/audit.py", "models.reflect (medium effort)", "none (structured output)",
                  "the night sweep, after Manager, once a week"),
    "builder": Call("Builder", "Change the engine on a branch in a sandboxed worktree",
                    "prompts/builder.md", "models.builder", "files in the worktree, read-only git", "the owner asks for a change in chat"),
    "smoketest": Call("Tooling", "Check that Claude Code answers", "inline in smoketest.py", "models.triage", "none", "by hand"),
    "debug": Call("Tooling", "One-shot question via /claude", "the message itself", "models.chat", "none", "the /claude command"),
}
