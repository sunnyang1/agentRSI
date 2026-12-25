import random

from adl_lite.models import Event, EventChain, EventType


def append_agent_events(
    agent_id: int, *, cids: list[str], chains: dict[str, EventChain], events_per_agent: int
) -> list[str]:
    errors: list[str] = []
    rng = random.Random(agent_id)
    for _ in range(events_per_agent):
        cid = rng.choice(cids)
        chain = chains[cid]
        try:
            chain.append(
                Event(
                    concept_id=cid,
                    event_type=EventType.EVIDENCE,
                    actor=f"agent-{agent_id}",
                    reasoning=f"agent-{agent_id} evidence",
                    payload={"seq": rng.randint(0, 2**30)},
                )
            )
        except Exception as exc:
            errors.append(str(exc))
    return errors
