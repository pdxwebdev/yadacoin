"""Shared knobs for Playwright regnet tests.

The lab browser runner sets these environment variables so the UI can move
the activation fork without editing test files.
"""

import os

START = int(os.environ.get("YADA_BROWSER_START_HEIGHT", "624428"))
V8 = int(os.environ.get("YADA_BROWSER_V8_HEIGHT", str(START + 1)))

FORKS = {
    "KEL_MULTI_ROTATION_FORK": V8,
    "KEL_ROTATION_PAIR_REMOVAL_FORK": 10**9,
    "TOKEN_OPERATIONS_FORK": V8,
    "PQ_COMMITMENT_FORK": V8,
    "PQ_SIGNATURE_FORK": V8,
    "ML_KEM_FORK": V8,
    "CREDENTIAL_CLAIMS_FORK": V8,
}
