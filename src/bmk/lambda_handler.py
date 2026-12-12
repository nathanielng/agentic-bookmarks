"""AWS Lambda entry point for cloud mode: API Gateway HTTP API events, through Mangum, to the web app.

Only the deployed package has Mangum (infra/requirements.lock); nothing else imports this module.
"""

from mangum import Mangum

from .api import create_app

handler = Mangum(create_app(), lifespan="off")
