"""The k3d probe's web phase: cells 10 to 14.

Cell 10 starts the web with no worker anywhere and expects it Ready, and a
build in it to end as an outage. Cell 11 applies the workers' Service and two
worker pods, runs two web pods and builds hello-deck in each through the one
Service. The first build runs with the run's one node cordoned, so the pod that
replaces a spent worker cannot be scheduled until the probe releases the node:
the second step can only reach the idle worker, and once the build is over no
replacement may have been scheduled. After the release both first pods must
have been replaced, one life ended by each step. Cell 12 sends the
workers a hello under a wrong key and one that reflects the worker's own
direction, and expects both refused and no pod spent. Cell 13 shows, from inside
a worker pod, that the build and wire users send nothing off the loopback and open
TCP only there, and, from a web pod, that a port of the worker pod other than the
worker's own drops what reaches it although a process listens there and a policy
of the probe's own admits the web's pods to every port, once the cluster enforces
that policy on the worker pods. Cell 14 builds a deck whose theme is installed
nowhere and expects the toolchain's words, naming it, in the web's failure.
"""

import contextlib
import json
from collections.abc import Callable, Generator, Iterable
from typing import cast

from logline import Outcome as LineOutcome
from probe_build_worker_harness import refuse, say
from probe_build_worker_k3d_builds import (
    CLIENT_SECONDS,
    build_outcome,
    copy_deck,
    printed_line,
    run_program,
)
from probe_build_worker_k3d_cluster import (
    IN_NAMESPACE,
    Completed,
    Document,
    Run,
)
from probe_build_worker_k3d_lives import (
    TERMINATION_WINDOW_SECONDS,
    WORKER_SELECTOR,
    poll,
)
from probe_build_worker_k3d_manifests import (
    INBOUND_PROBE_POLICY,
    WEB_CONTAINER,
    WITNESS,
    WORKER_CONTAINER,
    WORKER_LABEL,
    inbound_probe_policy,
)
from probe_build_worker_web import (
    EGRESS_PROGRAM,
    EGRESS_USERS,
    FAILING_DECK,
    FAILING_SLIDES,
    HELLO_PROGRAM,
    INBOUND_PROGRAM,
    Outcome,
    delivers_the_deck,
    fails_naming_the_theme,
    is_an_outage,
)

from presentator.host.worker_serving import CONNECTION_EVENT
from presentator.host.worker_wire import SERVICE_NAME

WEB_PODS = 2
WORKER_PODS = 2
# Long enough for a pod that a spent life made terminal to show it.
SETTLE_SECONDS = 5
HELLOS = {"wrong key": False, "reflected": False, "true": True}
LOOPBACK = "loopback"
POD_LOOPBACK = "127.0.0.1"
CONNECTED = "connected"
DROPPED = "EPERM"
TIMED_OUT = "timeout"
# The errno's name the inbound probe prints for a connection a NetworkPolicy
# rejects: the cluster answers it with an ICMP port-unreachable.
REFUSED = "ECONNREFUSED"


def web_selector(deployment: Document) -> str:
    """The Deployment's `spec.selector.matchLabels` as a label selector."""
    labels = deployment["spec"]["selector"]["matchLabels"]
    return ",".join(f"{key}={value}" for key, value in labels.items())


def apply_secrets(run: Run, secrets: list[Document]) -> None:
    """Apply the Secrets from stdin; a failure names only the exit status.

    The command's stderr is not quoted: a rejected object may be echoed in it.
    """
    stream = "\n---\n".join(json.dumps(secret) for secret in secrets)
    done = run("kubectl apply --filename -", stdin=stream, check=False)
    if done.returncode:
        refuse(f"applying the Secrets ended {done.returncode}")


def list_pods(run: Run, selector: str) -> list[Document]:
    """The Pods the selector names, oldest first; none if kubectl cannot list them."""
    answer = run(
        "kubectl get pods --output json",
        *("--selector", selector, *IN_NAMESPACE),
        check=False,
    )
    items: list[Document] = (
        json.loads(answer.stdout)["items"] if answer.returncode == 0 else []
    )
    return sorted(
        items,
        key=lambda pod: (pod["metadata"]["creationTimestamp"], pod["metadata"]["name"]),
    )


def is_ready(pod: Document) -> bool:
    """Whether the Pod's Ready condition is True."""
    conditions = pod.get("status", {}).get("conditions", [])
    return any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)


def uids_of(pods: list[Document]) -> frozenset[str]:
    """The uids of the Pods."""
    return frozenset(pod["metadata"]["uid"] for pod in pods)


def await_ready(
    run: Run, selector: str, count: int, *, apart_from: frozenset[str] = frozenset()
) -> tuple[list[Document], bool]:
    """Poll until `count` Pods are listed, all Ready, none a uid of `apart_from`."""

    def settled(pods: list[Document]) -> bool:
        return len(pods) == count and all(
            is_ready(pod) and pod["metadata"]["uid"] not in apart_from for pod in pods
        )

    return poll(run, lambda: list_pods(run, selector), settled, [])


def web_restarts(web: Document) -> int:
    """The web container's restartCount."""
    statuses = web.get("status", {}).get("containerStatuses", [])
    return next((s["restartCount"] for s in statuses if s["name"] == WEB_CONTAINER), 0)


def pod_logs(run: Run, selector: str, *options: str) -> Completed:
    """What `kubectl logs` gives for the Pods the selector names."""
    return run(
        "kubectl logs --selector",
        selector,
        *("--tail=-1", *options, *IN_NAMESPACE),
        check=False,
    )


def print_web_logs(run: Run, number: int, selector: str) -> None:
    """Print the end of the web's log and of its previous life's."""
    for title, options in (("log", ()), ("previous log", ("--previous",))):
        answer = pod_logs(run, selector, *options)
        tail = (answer.stdout + answer.stderr)[-2000:]
        say(f"cell {number}: the web's {title}:\n{tail}")


def print_worker_logs(run: Run, number: int) -> None:
    """Print the end of the log of each worker Pod that exists."""
    answer = pod_logs(run, WORKER_SELECTOR, "--prefix", "--container", WORKER_CONTAINER)
    say(f"cell {number}: the workers' log:\n{(answer.stdout + answer.stderr)[-2000:]}")


def followed_worker_lines(run: Run) -> Generator[str]:
    """The lines the worker pods write from now on, each as it is written.

    A replaced worker pod takes its log with it, so the lines are followed from
    before a build starts rather than read from the pods the build left; the
    runner starts the follow when `watch` is called, and it ends with the pods
    it started on, or at the build's own bound.
    """
    bound = CLIENT_SECONDS + TERMINATION_WINDOW_SECONDS
    return run.watch(
        f"timeout {bound} kubectl logs --selector",
        WORKER_SELECTOR,
        *("--container", WORKER_CONTAINER, "--follow", "--tail=0"),
        *("--max-log-requests", str(WORKER_PODS), *IN_NAMESPACE),
    )


def ended_ok(text: str) -> bool:
    """Whether the log line is a connection of the worker service that ended ok."""
    try:
        line: object = json.loads(text)
    except ValueError:
        return False
    if not isinstance(line, dict):
        return False
    fields = cast("dict[str, object]", line)
    return (
        fields.get("event") == CONNECTION_EVENT
        and fields.get("service") == SERVICE_NAME
        and fields.get("outcome") == LineOutcome.OK
    )


def connection_line_problem(lines: Iterable[str]) -> str | None:
    """Why the followed worker lines show no connection that ended ok, else None."""
    if any(ended_ok(text) for text in lines):
        return None
    return f"the workers wrote no new {CONNECTION_EVENT} line that ended ok"


def container_port(workload: Document, container: str) -> int:
    """The first port the workload's container of that name declares."""
    spec = workload["spec"]["template"]["spec"]
    named = next(c for c in spec["containers"] if c["name"] == container)
    return named["ports"][0]["containerPort"]


def web_without_workers(run: Run, selector: str) -> tuple[str | None, str]:
    """Await the one web pod with no worker anywhere; give the problem and its name."""
    pods, ready = await_ready(run, selector, 1)
    if not ready:
        return f"the web was not Ready within {TERMINATION_WINDOW_SECONDS} s", ""
    (web,) = pods
    problem = None
    if web_restarts(web):
        problem = f"the web's restartCount is {web_restarts(web)}, expected 0"
    elif list_pods(run, WORKER_SELECTOR):
        problem = "a worker pod exists before the workers were applied"
    return problem, web["metadata"]["name"]


def unavailable_without_a_worker(
    run: Run, deployment: Document, selector: str
) -> str | None:
    """Cell 10: the web is Ready with no worker, and a build there is an outage."""
    problem, name = web_without_workers(run, selector)
    if problem:
        return problem
    say("cell 10: the web is Ready with no worker pod and no Service, restarts 0")
    outcome = copy_deck(run, deployment, name) or build_outcome(run, deployment, name)
    if isinstance(outcome, str):
        return outcome
    if not is_an_outage(outcome):
        return f"a build that found no worker did not end as an outage: {outcome}"
    say(
        "cell 10: a build that finds no worker fails as an outage, its step unavailable"
    )
    return None


def two_ready_pods(
    run: Run, selector: str, workers: str
) -> tuple[list[Document], str | None]:
    """Apply the workers, run two web pods; give them once both kinds are Ready."""
    run("kubectl apply --filename -", stdin=workers)
    run("kubectl scale deployment web", "--replicas", str(WEB_PODS), *IN_NAMESPACE)
    webs, web_ready = await_ready(run, selector, WEB_PODS)
    _, worker_ready = await_ready(run, WORKER_SELECTOR, WORKER_PODS)
    if web_ready and worker_ready:
        return webs, None
    waited = f"within {TERMINATION_WINDOW_SECONDS} s"
    return webs, f"two web pods and two worker pods were not Ready {waited}"


def delivering_outcome(
    run: Run, deployment: Document, web: Document, worker_lines: Iterable[str]
) -> Outcome | str:
    """The outcome of the web pod's build, or why it did not deliver.

    `worker_lines` was followed from before the build, so a line it yields is the
    build's own; the worker writes it after the hand-over and the sweep, so it is
    awaited.
    """
    name = web["metadata"]["name"]
    outcome = build_outcome(run, deployment, name)
    if isinstance(outcome, str):
        return outcome
    if not delivers_the_deck(outcome):
        return f"{name} did not deliver: {outcome}"
    problem = connection_line_problem(worker_lines)
    return f"{name} delivered, but {problem}" if problem else outcome


def hold_problem(run: Run, first_workers: frozenset[str]) -> str | None:
    """Why a replacement of the first worker pods was scheduled while the node was held.

    A Pod the scheduler has not bound has no `spec.nodeName`; the cordon keeps a
    replacement there, so a node name on one breaks the hold.
    """
    for pod in list_pods(run, WORKER_SELECTOR):
        node = pod.get("spec", {}).get("nodeName")
        if pod["metadata"]["uid"] not in first_workers and node:
            name = pod["metadata"]["name"]
            return f"the hold did not hold: {name} was scheduled to {node}"
    return None


def first_build_problem(run: Run, deployment: Document, first: Document) -> str | None:
    """Why the first build did not take both workers while their replacements were held.

    The node stays cordoned from before the build until its outcome and the hold
    are read, and is released whatever the build did.
    """
    first_workers = uids_of(list_pods(run, WORKER_SELECTOR))
    with contextlib.closing(followed_worker_lines(run)) as worker_lines:
        run("kubectl cordon", run.node)
        try:
            outcome = delivering_outcome(run, deployment, first, worker_lines)
            problem = (
                outcome
                if isinstance(outcome, str)
                else hold_problem(run, first_workers)
            )
        finally:
            run("kubectl uncordon", run.node)
    if problem:
        return problem
    _, replaced = await_ready(
        run, WORKER_SELECTOR, WORKER_PODS, apart_from=first_workers
    )
    if not replaced:
        return "the first build's two steps did not take both worker pods"
    return None


def built_over_two_workers(
    run: Run, deployment: Document, selector: str, workers: str
) -> str | None:
    """Cell 11: two web pods build through one Service over two worker pods."""
    webs, problem = two_ready_pods(run, selector, workers)
    if problem:
        return problem
    first, second = webs
    if problem := first_build_problem(run, deployment, first):
        return problem
    if problem := copy_deck(run, deployment, second["metadata"]["name"]):
        return problem
    with contextlib.closing(followed_worker_lines(run)) as worker_lines:
        outcome = delivering_outcome(run, deployment, second, worker_lines)
    if isinstance(outcome, str):
        return outcome
    say(
        f"cell 11: {first['metadata']['name']} and {second['metadata']['name']} built "
        f"and exported hello-deck through one Service; the first build's two steps "
        f"took both worker pods while the node held their replacements unscheduled"
    )
    return None


def both_kinds_ready(
    run: Run, selector: str
) -> tuple[list[Document], list[Document]] | str:
    """The two web pods and the two worker pods once all are Ready, else why not."""
    webs, ready = await_ready(run, selector, WEB_PODS)
    workers, settled = await_ready(run, WORKER_SELECTOR, WORKER_PODS)
    if ready and settled:
        return webs, workers
    return f"the pods were not Ready within {TERMINATION_WINDOW_SECONDS} s"


def hellos_refused_unspent(run: Run, selector: str) -> str | None:
    """Cell 12: a wrong-key and a reflected hello are refused and spend no life."""
    pods = both_kinds_ready(run, selector)
    if isinstance(pods, str):
        return pods
    webs, workers = pods
    web = webs[0]
    done = run_program(run, web["metadata"]["name"], WEB_CONTAINER, HELLO_PROGRAM)
    said = printed_line(done)
    if isinstance(said, str):
        return said
    if said != HELLOS:
        return f"the workers proved themselves to {said}, expected {HELLOS}"
    run.effects.sleep(SETTLE_SECONDS)
    after, held = await_ready(run, WORKER_SELECTOR, WORKER_PODS)
    if not held or uids_of(after) != uids_of(workers):
        return "the hellos spent a worker's life: its pod was replaced"
    say(
        "cell 12: a wrong-key hello and a reflected hello were refused, a true "
        "hello was served, and both worker pods kept their uids and stayed Ready"
    )
    return None


def attempts_of(said: dict[str, object], user: str) -> dict[str, str] | None:
    """How the user's attempts ended, or None if the probe printed none of them."""
    attempts = said.get(user)
    if not isinstance(attempts, dict):
        return None
    return {
        str(target): str(end)
        for target, end in cast("dict[object, object]", attempts).items()
    }


def egress_problem(said: dict[str, object], targets: tuple[str, ...]) -> str | None:
    """Why the users' attempts did not end at the loopback and nowhere else.

    Both users must have tried the loopback and every target, so a probe that
    printed less proves nothing.
    """
    for user in EGRESS_USERS:
        attempts = attempts_of(said, user)
        if attempts is None:
            return f"the egress probe printed no attempts of the {user} user"
        if missing := [name for name in (LOOPBACK, *targets) if name not in attempts]:
            return f"the {user} user's attempts lack {missing}"
        if (loopback := attempts[LOOPBACK]) != CONNECTED:
            return f"the {user} user's connection to the loopback ended {loopback}"
        reached = {t: attempts[t] for t in targets if attempts[t] != DROPPED}
        if reached:
            return f"the {user} user's new sockets off the loopback ended {reached}"
    return None


def reach_end(run: Run, pod: Document, container: str, target: str) -> str:
    """How a new connection from the pod's container to HOST:PORT ended, or why not."""
    said = printed_line(
        run_program(
            run, pod["metadata"]["name"], container, INBOUND_PROGRAM, "reach", target
        )
    )
    return said if isinstance(said, str) else str(said.get("end"))


def admission_problem(
    run: Run, deployment: Document, witness: Document, build_target: str
) -> str | None:
    """Relabel the witness, apply the probe's policy; why the cluster took either not.

    The witness is a web pod the workers' own NetworkPolicy rejects, so its
    connection to a worker's build port is refused until the probe's policy,
    which admits it, is in force on the worker pods. The refusal first shows the
    relabel and the workers' policy are in force, and the connection after it
    shows the probe's policy is.
    """
    name = witness["metadata"]["name"]
    run(
        "kubectl label pod",
        name,
        f"{WORKER_LABEL}={WITNESS}",
        "--overwrite",
        *IN_NAMESPACE,
    )
    first, refused = poll(
        run,
        lambda: reach_end(run, witness, WEB_CONTAINER, build_target),
        lambda end: end == REFUSED,
        "",
    )
    if not refused:
        return (
            f"the workers' policy did not refuse the relabelled web pod {name}'s "
            f"connection to {build_target} within {TERMINATION_WINDOW_SECONDS} s: "
            f"it ended {first}"
        )
    run(
        "kubectl apply --filename -",
        stdin=json.dumps(inbound_probe_policy(deployment)),
    )
    last, admitted = poll(
        run,
        lambda: reach_end(run, witness, WEB_CONTAINER, build_target),
        lambda end: end == CONNECTED,
        "",
    )
    if not admitted:
        return (
            f"the cluster did not admit the web pod {name} to {build_target} by the "
            f"probe's policy within {TERMINATION_WINDOW_SECONDS} s: it ended {last}"
        )
    return None


def inbound_problem(
    run: Run,
    deployment: Document,
    webs: tuple[Document, Document],
    worker: Document,
    worker_port: int,
) -> str | None:
    """Why a web pod's connection to a listener in the worker pod was not dropped.

    The listener is on a port other than the worker's own. The workers'
    NetworkPolicy drops such a connection too, so a policy of the probe's own
    admits the web's pods to every port while the connection is tried: only the
    pod's packet filter can drop it then. The connection is tried once the
    cluster admits a relabelled web pod to the worker's build port by that
    policy, and the listener, which lives for a bounded time, opens after that.
    It must answer on the pod's loopback, or its timeout would say nothing.
    """
    web, witness = webs
    try:
        if problem := admission_problem(
            run, deployment, witness, f"{worker['status']['podIP']}:{worker_port}"
        ):
            return problem
        listening = printed_line(
            run_program(
                run,
                worker["metadata"]["name"],
                WORKER_CONTAINER,
                INBOUND_PROGRAM,
                "listen",
            )
        )
        if isinstance(listening, str):
            return listening
        port = listening.get("port")
        loopback = f"{POD_LOOPBACK}:{port}"
        if (own := reach_end(run, worker, WORKER_CONTAINER, loopback)) != CONNECTED:
            return (
                f"the listener in the worker pod did not answer on its loopback: {own}"
            )
        target = f"{worker['status']['podIP']}:{port}"
        end = reach_end(run, web, WEB_CONTAINER, target)
    finally:
        run(
            "kubectl delete networkpolicy --ignore-not-found",
            INBOUND_PROBE_POLICY,
            *IN_NAMESPACE,
            check=False,
        )
        run(
            "kubectl delete pod --ignore-not-found",
            witness["metadata"]["name"],
            *IN_NAMESPACE,
            check=False,
        )
    if end != TIMED_OUT:
        return f"a web pod's connection to {target} ended {end}"
    return None


def reaches_only_the_loopback(
    run: Run, deployment: Document, web_port: int, worker_port: int
) -> str | None:
    """Cell 13: the build and wire users stay on the loopback, no other port is open."""
    pods = both_kinds_ready(run, web_selector(deployment))
    if isinstance(pods, str):
        return pods
    webs, workers = pods
    web, (worker, other) = webs[0], workers
    targets = (
        f"{web['status']['podIP']}:{web_port}",
        f"{other['status']['podIP']}:{worker_port}",
    )
    said = printed_line(
        run_program(
            run, worker["metadata"]["name"], WORKER_CONTAINER, EGRESS_PROGRAM, *targets
        )
    )
    if isinstance(said, str):
        return said
    problem = egress_problem(said, targets) or inbound_problem(
        run, deployment, (web, webs[1]), worker, worker_port
    )
    if problem:
        return problem
    say(
        f"cell 13: the build and wire users reached the loopback and got {DROPPED} "
        f"to {', '.join(targets)}; the replies of the accepted connections passed "
        f"in cell 11's builds; with every port of the worker pod admitted by "
        f"policy, a web pod's connection to a port where a process listens, "
        f"other than the worker's, ended in a {TIMED_OUT}"
    )
    return None


def failing_deck_reaches_the_web(
    run: Run, deployment: Document, selector: str
) -> str | None:
    """Cell 14: the words of a failed build reach the web that asked for it.

    The step, the controller and the sender run as three users in the pod, so the
    words arrive only if the sender reads them through what it is handed.
    """
    pods = both_kinds_ready(run, selector)
    if isinstance(pods, str):
        return pods
    webs, _ = pods
    name = webs[0]["metadata"]["name"]
    deck = run.directory / FAILING_DECK
    deck.mkdir(parents=True)
    (deck / "slides.md").write_text(FAILING_SLIDES, encoding="utf-8")
    if problem := copy_deck(run, deployment, name, deck):
        return problem
    outcome = build_outcome(run, deployment, name, FAILING_DECK)
    if isinstance(outcome, str):
        return outcome
    if not fails_naming_the_theme(outcome):
        return f"{name}'s build of the failing deck did not name its theme: {outcome}"
    say("cell 14: a failed build reached the web with words naming its missing theme")
    return None


def web_cells(
    run: Run, deployment: Document, workers: Document, worker_documents: str
) -> list[tuple[int, Callable[[], str | None]]]:
    """The cells of the web phase, each as its number and its judgement."""
    selector = web_selector(deployment)
    web_port = container_port(deployment, WEB_CONTAINER)
    worker_port = container_port(workers, WORKER_CONTAINER)
    return [
        (10, lambda: unavailable_without_a_worker(run, deployment, selector)),
        (
            11,
            lambda: built_over_two_workers(run, deployment, selector, worker_documents),
        ),
        (12, lambda: hellos_refused_unspent(run, selector)),
        (13, lambda: reaches_only_the_loopback(run, deployment, web_port, worker_port)),
        (14, lambda: failing_deck_reaches_the_web(run, deployment, selector)),
    ]
