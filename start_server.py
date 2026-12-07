"""Production server startup helper.

Environment variables must be set externally before running this script.
See .env.example for the full list of required variables.

Required:
    MEDIA_HOUSE_ADMIN_PASSWORD
    MEDIA_HOUSE_SECRET_KEY
    MEDIA_HOUSE_WEBHOOK_SECRET
    MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET
    MEDIA_HOUSE_CORS_ORIGINS

Example:
    export MEDIA_HOUSE_ADMIN_PASSWORD='your-password'
    export MEDIA_HOUSE_SECRET_KEY='your-32-char-key'
    export MEDIA_HOUSE_WEBHOOK_SECRET='webhook-secret'
    export MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET='payment-webhook-secret'
    export MEDIA_HOUSE_CORS_ORIGINS='https://your-domain.com'
    python start_server.py
"""

import os
import sys

# Verify required environment variables are set
required_vars = [
    "MEDIA_HOUSE_ADMIN_PASSWORD",
    "MEDIA_HOUSE_SECRET_KEY",
    "MEDIA_HOUSE_WEBHOOK_SECRET",
    "MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET",
    "MEDIA_HOUSE_CORS_ORIGINS",
]

missing = [var for var in required_vars if not os.environ.get(var)]
if missing:
    print("ERROR: Missing required environment variables:")
    for var in missing:
        print(f"  - {var}")
    print("\nSet them before running this script. See .env.example for details.")
    sys.exit(1)

import uvicorn
from media_house_api.main import create_app_for_prod

uvicorn.run(create_app_for_prod, host="127.0.0.1", port=8011, factory=True)