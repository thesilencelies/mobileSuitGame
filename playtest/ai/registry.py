"""Model registry and factory for NetFrame AI agents.

Exposes the four selectable AI models:
- ``heuristic`` (default): two-level Team + Per-Frame heuristic policy scorer
- ``goal_oriented``: extensible strategic sub-goal progress agent
- ``monte_carlo``: determinized two-sided Monte Carlo rollout board evaluator
- ``monte_carlo_goal``: determinized Monte Carlo rollouts guided by active sub-goals

``make_agent(...)`` is automatically discovered by ``playtest.server.ai_bridge``
so selecting a model in ``aiParams["model"]`` works seamlessly across the web
app setup screen, mid-game settings drawer, exported logs, arena, and GA.

Strictly isolated: imports only stdlib and sibling ``playtest.ai.*`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from .agent import Agent
from .goal_agent import GoalOrientedAgent
from .monte_carlo_agent import MonteCarloAgent
from .monte_carlo_goal_agent import MonteCarloGoalAgent
from .params import AIParams
from .policy import LearnedPolicyStore, PolicyBundle

DEFAULT_MODEL = "heuristic"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    name: str
    description: str
    cls: type

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
        }


_REGISTRY: dict[str, ModelSpec] = {}


def register_model(spec: ModelSpec) -> ModelSpec:
    _REGISTRY[spec.id] = spec
    return spec


def list_models() -> list[dict[str, str]]:
    """Return metadata dicts for all registered AI models in UI display order."""
    return [spec.to_dict() for spec in _REGISTRY.values()]


def model_ids() -> tuple[str, ...]:
    return tuple(_REGISTRY.keys())


def resolve_model_id(
    model: Optional[str] = None,
    params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
) -> str:
    """Resolve canonical model ID from explicit arg or ``params['model']``."""
    raw = model
    if not raw and isinstance(params, Mapping):
        raw = params.get("model") or params.get("aiModel")
    if raw:
        key = str(raw).strip().lower()
        if key in _REGISTRY:
            return key
    return DEFAULT_MODEL


def make_agent(
    seat: int,
    catalogue: Mapping[str, Mapping[str, Any]],
    params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
    seed: int = 0,
    name: Optional[str] = None,
    decks: Optional[Sequence[str]] = None,
    learned_policies: Optional[LearnedPolicyStore] = None,
    model: Optional[str] = None,
    **kwargs: Any,
) -> Any:
    """Instantiate the requested AI model using the standard Agent contract."""
    mid = resolve_model_id(model, params)
    spec = _REGISTRY[mid]
    agent_name = name or mid
    if spec.cls is Agent:
        return Agent(
            seat=seat,
            catalogue=catalogue,
            params=params,
            seed=seed,
            name=agent_name,
            decks=decks,
            learned_policies=learned_policies,
        )
    return spec.cls(
        seat=seat,
        catalogue=catalogue,
        params=params,
        seed=seed,
        name=agent_name,
        decks=decks,
        learned_policies=learned_policies,
        **kwargs,
    )


# Built-in AI models (order determines UI selector order).
register_model(
    ModelSpec(
        id="heuristic",
        name="Heuristic",
        description=(
            "Two-level Team + Per-Frame tactical scorer balancing offense, "
            "survival, focus fire, and objective positioning."
        ),
        cls=Agent,
    )
)
register_model(
    ModelSpec(
        id="goal_oriented",
        name=GoalOrientedAgent.model_name,
        description=GoalOrientedAgent.model_description,
        cls=GoalOrientedAgent,
    )
)
register_model(
    ModelSpec(
        id="monte_carlo",
        name=MonteCarloAgent.model_name,
        description=MonteCarloAgent.model_description,
        cls=MonteCarloAgent,
    )
)
register_model(
    ModelSpec(
        id="monte_carlo_goal",
        name=MonteCarloGoalAgent.model_name,
        description=MonteCarloGoalAgent.model_description,
        cls=MonteCarloGoalAgent,
    )
)
