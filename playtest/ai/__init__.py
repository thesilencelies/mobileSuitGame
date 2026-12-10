"""The NetFrame playtest AI.

An agent plays a seat through exactly the command interface a human uses. It
is handed `view_for(state, seat)` -- the same redacted dict the web client
gets -- and returns one `Command`. It is never given a `GameState`, so it
cannot read the opponent's hand, deck order or face-down commitments: that
information is not in its inputs at all.

    from playtest.ai import Agent, params_from_dict
    from playtest.engine import catalogue_json, load_cards, view_for

    agent = Agent(seat=1, catalogue=catalogue_json(load_cards()), seed=7)
    command = agent.act(view_for(state, 1))

The server serves the parameter schema for `GET /api/ai/params` from
`playtest.ai.PARAM_SCHEMA` (a plain list of dicts) or, with presets and
defaults included, `playtest.ai.params_schema()`.

`python -m playtest.ai.arena` plays headless AI-vs-AI matches and compares
parameter sets; that is how the defaults were tuned.
"""

from .agent import Agent
from .baseline import BaiterAgent, CamperAgent, GreedyAgent, RandomAgent
from .goal_agent import GoalOrientedAgent
from .monte_carlo_agent import MonteCarloAgent
from .monte_carlo_goal_agent import MonteCarloGoalAgent
from .registry import (
    DEFAULT_MODEL,
    list_models,
    make_agent,
    model_ids,
    resolve_model_id,
)
from .params import (
    DEFAULT_PRESET,
    FRAME_PARAM_NAMES,
    PARAM_SCHEMA,
    PRESETS,
    TEAM_PARAM_NAMES,
    AIParams,
    params_from_dict,
    params_schema,
    preset,
)
from .policy import (
    DECK_BASELINES,
    DEFAULT_LEARNED_PATH,
    FRAME_DEFAULT_ROLES,
    FRAME_GENOME_KEYS,
    ROLE_ORDER,
    ROLES,
    TEAM_GENOME_KEYS,
    DeckPolicyBaseline,
    FramePolicy,
    LearnedPolicyStore,
    PolicyBundle,
    ResolvedFramePolicy,
    RoleSpec,
    TeamPolicy,
    decode_frame_genome,
    decode_team_genome,
    default_role_for,
    encode_frame_genome,
    encode_team_genome,
    genome_bounds,
    load_learned_policies,
    policy_schema,
    save_learned_policies,
)

__all__ = [
    "Agent",
    "GoalOrientedAgent",
    "MonteCarloAgent",
    "MonteCarloGoalAgent",
    "DEFAULT_MODEL",
    "list_models",
    "make_agent",
    "model_ids",
    "resolve_model_id",
    "RandomAgent",
    "GreedyAgent",
    "CamperAgent",
    "BaiterAgent",
    "AIParams",
    "PARAM_SCHEMA",
    "PRESETS",
    "DEFAULT_PRESET",
    "TEAM_PARAM_NAMES",
    "FRAME_PARAM_NAMES",
    "params_from_dict",
    "params_schema",
    "preset",
    "ROLES",
    "ROLE_ORDER",
    "RoleSpec",
    "DECK_BASELINES",
    "DeckPolicyBaseline",
    "FRAME_DEFAULT_ROLES",
    "default_role_for",
    "FramePolicy",
    "TeamPolicy",
    "PolicyBundle",
    "ResolvedFramePolicy",
    "LearnedPolicyStore",
    "DEFAULT_LEARNED_PATH",
    "load_learned_policies",
    "save_learned_policies",
    "policy_schema",
    "TEAM_GENOME_KEYS",
    "FRAME_GENOME_KEYS",
    "genome_bounds",
    "encode_frame_genome",
    "decode_frame_genome",
    "encode_team_genome",
    "decode_team_genome",
]
