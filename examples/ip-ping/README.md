# IP ping: two native_sim nodes on a simulated network

A two-node topology over an `ip` medium: each node is `node/` (Zephyr networking and its net
shell), built for `native_sim/native/64`. Jigworks puts the nodes on a network of the attempt's
own (a bridge and a TAP per node, in a user namespace) and gives each its MAC and address
(`192.0.2.1`, `.2`). The host side is `192.0.2.254`.

* **`clean`**: the host pings both nodes, then the client pings the server 20 times from its
  shell.
* **`lossy`**: the same with 50 ms of delay and 20% loss on the link, each direction.

Linux only, with the network helper installed once (`sudo jigworks netns install`; see
[operating.md](../../docs/operating.md#simulated-networks)).

```sh
jigworks check
jigworks run --test ping
```

Measured (Dec 2026, Zephyr 4.2.0, on the Linux host): `clean` 20/20 replies at ~38 ms average,
`lossy` 5/20 at ~152 ms.
