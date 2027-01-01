"""The lab's MCP sign-in check (homelab-apps docs/platform/mcp.md, "The verifier"). Copy this file unchanged."""
import logging
import os
import time

import anyio.to_thread
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings


class LabTokenVerifier:
    """authentik's access token: signed by a key in the provider's JWKS, its issuer, audience = the client id
    (authentik has no RFC 8707 resource indicators), not expired. The caller is `sub`, a username."""

    def __init__(self, issuer, client_id, resource_url, jwks_url, keys=None):
        self.issuer, self.client_id, self.resource_url, self.jwks_url = issuer, client_id, resource_url, jwks_url
        self.keys = keys or jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300, timeout=10)

    async def verify_token(self, token):
        try:
            key = await anyio.to_thread.run_sync(self.keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(token, key.key, algorithms=[key.algorithm_name], audience=self.client_id,
                                issuer=self.issuer, options={'require': ['exp', 'iss', 'aud', 'sub']})
        except jwt.PyJWKClientConnectionError as error:  # every call answers 401 until the keys can be read
            logging.getLogger(__name__).error('MCP sign-in keys unreachable at %s: %s', self.jwks_url, error)
            return None
        except jwt.PyJWTError:
            return None
        if not isinstance(claims['sub'], str) or not claims['sub']:
            return None
        return AccessToken(token=token, client_id=self.client_id, scopes=str(claims.get('scope', '')).split(),
                           expires_at=int(claims['exp']), resource=self.resource_url, subject=claims['sub'],
                           claims=claims)


def lab_mcp_auth(env=os.environ, keys=None):
    """(AuthSettings, LabTokenVerifier) from the mcp block's values: MCPServer(..., auth=..., token_verifier=...)."""
    verifier = LabTokenVerifier(env['MCP_ISSUER'], env['MCP_CLIENT_ID'], env['MCP_RESOURCE_URL'],
                                env['MCP_JWKS_URL'], keys)
    return AuthSettings(issuer_url=verifier.issuer, resource_server_url=verifier.resource_url,
                        validate_token_resource=True), verifier


class LocalSigner:
    """For tests: a signing key of its own, standing in for authentik's JWKS (`keys=`), and tokens it signs."""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def get_signing_key_from_jwt(self, token):
        return jwt.PyJWK.from_dict({**jwt.algorithms.RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True),
                                    'alg': 'RS256'})

    def token(self, env=os.environ, sub='davidlarrimore', ttl=3600, **claims):
        now = int(time.time())
        claims = {'iss': env['MCP_ISSUER'], 'aud': env['MCP_CLIENT_ID'], 'sub': sub, 'iat': now, 'exp': now + ttl,
                  'scope': 'openid offline_access', **claims}
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, self.private, 'RS256')
