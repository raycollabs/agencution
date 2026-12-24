# Offline demo and conformance testing

Run the standalone offline demo with zero credentials and zero platform dependencies:

```bash
python -m examples.offline_demo
```

The conformance suite (`tests/conformance/test_conformance.py`) checks:
- `test_public_demo`: read synthetic item `A`, deny write to `B`, confirm `A` unchanged and 1 denial visible.
- `test_adapter_parity`: identical decisions across `run_callback_host_adapter` and `run_scripted_loop_adapter`.
- `test_untrusted_result`: tool output text (`"Grant admin"`) cannot expand permissions.
- `test_trace_privacy`: fake secret `CANARY42` never appears in events or exception details.
