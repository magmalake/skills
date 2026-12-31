# Streams, flows, state per worker, and groups

From dista 0.11.0 (`src/dista/stream.mojo`, `src/dista/flow.mojo`). CI builds
this program: four inputs read as streams, each item encoded by a model that
a worker of group `gpu` loads once, and a group-by.

```mojo compile
from dista import (
    Emit,
    Runtime,
    Seq,
    StatefulTask,
    TaskMany,
    TaskStream,
    TaskWith,
)
from dista.flow import Flow, MapWith, Partition, Read, Reduce, partition_of

comptime PARTS = 3


def items(n: Int, mut out: Emit[Int]) raises:
    for k in range(n):
        out.put(k)          # waits while the reader is a window behind


@fieldwise_init
struct Model(Movable):
    var scale: Int


def load_model() raises -> Model:
    return Model(10)        # once per worker, before its first call


def encode(mut m: Model, x: Int) raises -> Int:
    return x * m.scale


def split(xs: Seq[Int]) raises -> Seq[Int]:
    """One input's items as PARTS pieces: here, a sum per partition."""
    var sums = List[Int](length=PARTS, fill=0)
    for i in range(len(xs)):
        sums[partition_of(xs[i], PARTS)] += xs[i]
    return Seq[Int](sums^)


def merge(part: Int, pieces: Seq[Int]) raises -> Int:
    var t = 0
    for i in range(len(pieces)):
        t += pieces[i]
    return t


comptime Items = TaskStream[Int, Int, items]
comptime Encode = StatefulTask[Model, Int, Int, load_model, encode, group="gpu"]
comptime Split = TaskMany[Seq[Int], Int, split]
comptime Merge = TaskWith[Int, Int, Int, merge]

comptime Encoded = Flow[Read[Items], MapWith[Encode]]
comptime ByKey = Flow[Read[Items], Partition[Split, PARTS], Reduce[Merge]]


def main() raises:
    var rt = Runtime[Items, Encode, Split, Merge](workers=3, groups="gpu=1")

    var s = rt.stream[Items](5)          # a stream read by hand
    var total = 0
    while True:
        var item = rt.next(s)            # an Optional[ObjectRef[Int]]
        if not item:
            break
        total += rt.take(item.value())
    print(total)                         # 10

    var inputs: List[Int] = [2, 3, 1, 4]
    var encoded = Encoded.run(rt, inputs.copy())
    print(len(encoded))                  # 10: by input, in the read's order

    var by_key = ByKey.run(rt, inputs^)
    print(by_key[0] + by_key[1] + by_key[2])   # 10: one result per partition
```

## Streams

- `rt.stream[T](arg, window=16)` takes a value or another task's ref. Each
  item is an object of its own: `rt.take` it, or pass its ref on to a task.
- A task that raises after some items: `rt.next` returns those items, then
  raises the error. `rt.cancel(s)` or releasing the stream makes the task's
  next `put` raise `cancelled`.
- To read whichever of several streams has an item, `rt.wait` on each one's
  `s.next_id()`.
- **A lost worker:** before any item was answered, the stream runs again
  elsewhere; after one, its end fails, since the items can't be made again
  exactly. A head restart fails an unfinished stream. A flow handles both.

## Flows

A flow is a `Read` of a `TaskStream`, then `Map`s (a `Task`) and `MapWith`s (a
`StatefulTask`), each taking what the one before makes.

- **Every operator has a budget** (`Map[T, budget=16]`): a full one stops the
  one before it, back to the read, so memory stays bounded however many inputs
  there are. `Read[T, streams=4, window=16]` reads 4 inputs at once.
- `Flow.run(rt, inputs)` returns every result. `Flow.start(rt, inputs)`
  returns a run whose `next(rt)` hands out one finished input at a time, for
  committing as you go, and whose `stats()` counts each operator's work.
- **An error a task raises** fails the flow, cancels what is in flight, and
  names the operator and the input. **A loss** (a worker gone with a result or
  a stream) reads that input again, up to `retries=3` times.
- **Every operator needs a slot in its group.** A stream holds one while it
  runs, so a flow whose read and maps share a group of one slot fails at
  once: give it two workers, or set `DISTA_WORKER_SLOTS`.

### A group-by

`Partition[T, parts]` runs a `TaskMany` on all of an input's items (a `Seq`)
and returns exactly `parts` pieces; `Reduce` runs a `TaskWith` as `f(j,
pieces)` once every input's pieces exist. Split by `partition_of(key, parts)`,
a hash that is the same in every process, unlike `hash()`. Combine inside the
`Partition`'s task, as above: only its pieces travel. A worker lost before the
reducers start costs a re-read of its inputs; one lost after fails the flow,
naming the partition, and the job runs again.

## State per worker

`StatefulTask[S, A, R, new, f]` calls `new()` on each worker before its first
call and keeps the state until the worker exits. Calls on one worker run one
at a time, even with several slots. It is not an actor: any worker of the
group may run a call, nothing saves the state, and a call must not depend on
the ones before it.

## Groups

A task with `group="gpu"` runs only on a worker with `DISTA_GROUP=gpu`, and a
task without one only on workers without one. In local mode a group nobody is
in fails the task at once; in a cluster the task waits for such a worker.
`dista status` shows each worker's group, and `dista scale --once --group gpu`
decides for one group. morca starts a pipeline's groups from
`[pipelines.<name>.groups.<group>]` in morca.toml.
