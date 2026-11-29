"""The endpoint picker that registers a router pair as a Gateway API Inference Extension pool.

`picker` decides which router a request goes to from the router Lease and the router pods.
`watch` keeps that view current from the Kubernetes API, `ext_proc` answers the gateway's Envoy
external processing stream, and `cli` runs the three in one process. Only `ext_proc` and `cli`
need the `gateway` extra's gRPC packages.
"""
