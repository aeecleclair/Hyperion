import base64
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.core.auth import models_auth
from app.core.groups import models_groups
from app.core.groups.groups_type import AccountType
from app.core.permissions import models_permissions
from app.core.users import models_users
from app.utils.auth.providers import AuthPermissions
from tests.commons import (
    add_object_to_db,
    create_api_access_token,
    create_groups_with_permissions,
    create_user_with_groups,
)

group: models_groups.CoreGroup

user: models_users.CoreUser
external_user: models_users.CoreUser
ecl_user: models_users.CoreUser
access_token: str

valid_refresh_token = "ValidRefreshToken"
expired_refresh_token = "ExpiredRefreshToken"
revoked_refresh_token = "RevokedRefreshToken"


@pytest_asyncio.fixture(scope="module", autouse=True)
async def init_objects() -> None:
    global group
    group = await create_groups_with_permissions([AuthPermissions.app], "BDE")

    await add_object_to_db(
        models_permissions.CorePermissionAccountType(
            account_type=AccountType.student,
            permission_name=AuthPermissions.rallly.name,
        ),
    )
    await add_object_to_db(
        models_permissions.CorePermissionGroup(
            group_id=group.id,
            permission_name=AuthPermissions.nextcloud.name,
        ),
    )

    global user
    user = await create_user_with_groups(
        groups=[],
        email="email@myecl.fr",
        password="azerty",
    )

    global ecl_user
    ecl_user = await create_user_with_groups(
        groups=[group.id],
        email="email@etu.ec-lyon.fr",
        password="azerty",
    )

    global external_user
    external_user = await create_user_with_groups(
        groups=[],
        account_type=AccountType.external,
        email="external@myecl.fr",
        password="azerty",
    )

    global access_token
    access_token = create_api_access_token(user)

    valid_refresh_token_db = models_auth.RefreshToken(
        client_id="",
        created_on=datetime.now(UTC),
        expire_on=datetime.now(UTC) + timedelta(days=1),
        token=valid_refresh_token,
        user_id=user.id,
        scope=None,
    )
    await add_object_to_db(valid_refresh_token_db)

    expired_refresh_token_db = models_auth.RefreshToken(
        client_id="",
        created_on=datetime.now(UTC) - timedelta(days=1),
        expire_on=datetime.now(UTC) - timedelta(days=1),
        token=expired_refresh_token,
        user_id=user.id,
        scope=None,
    )
    await add_object_to_db(expired_refresh_token_db)

    revoked_refresh_token_db = models_auth.RefreshToken(
        client_id="",
        created_on=datetime.now(UTC),
        expire_on=datetime.now(UTC) + timedelta(days=1),
        revoked_on=datetime.now(UTC),
        token=revoked_refresh_token,
        user_id=user.id,
        scope=None,
    )
    await add_object_to_db(revoked_refresh_token_db)


@pytest.fixture(scope="module")
def auth_token(
    client: TestClient,
) -> str:
    response = client.post(
        "/auth/simple_token",
        data={
            "username": "email@myecl.fr",
            "password": "azerty",
        },
    )
    assert response.status_code == 200
    access_token = response.json()["access_token"]
    assert isinstance(access_token, str)
    return access_token


@pytest.fixture(scope="module")
def auth_token_of_an_allowed_group(
    client: TestClient,
) -> str:
    response = client.post(
        "/auth/simple_token",
        data={
            "username": "email@etu.ec-lyon.fr",
            "password": "azerty",
        },
    )
    assert response.status_code == 200
    access_token = response.json()["access_token"]
    assert isinstance(access_token, str)
    return access_token


@pytest.fixture(scope="module")
def auth_token_of_an_external(
    client: TestClient,
) -> str:
    response = client.post(
        "/auth/simple_token",
        data={
            "username": "external@myecl.fr",
            "password": "azerty",
        },
    )
    assert response.status_code == 200
    access_token = response.json()["access_token"]
    assert isinstance(access_token, str)
    return access_token


def test_simple_token(client: TestClient):
    response = client.post(
        "/auth/simple_token",
        data={
            "username": "email@myecl.fr",
            "password": "azerty",
        },
    )
    assert response.status_code == 200
    json = response.json()

    # Response data validation
    assert "access_token" in json
    assert json["token_type"] == "bearer"

    # The token is only used to validate an authorization request, it should be short-lived
    payload = jwt.decode(json["access_token"], options={"verify_signature": False})
    assert payload["scopes"] == "auth"
    assert payload["exp"] - payload["iat"] == 5 * 60

    # The given token should not allow to access API endpoints
    response = client.get(
        "/users/",
        headers={
            "Authorization": f"Bearer {json['access_token']}",
        },
    )
    assert response.status_code == 403  # forbidden
    assert (
        response.json()["detail"]
        == "Unauthorized, token does not contain at least one of the following scope_set [['API']]"
    )


def test_simple_token_with_non_normalized_email(client: TestClient):
    response = client.post(
        "/auth/simple_token",
        data={
            "username": " Email@MyECL.fr ",
            "password": "azerty",
        },
    )
    assert response.status_code == 200


def test_simple_token_with_invalid_password(client: TestClient):
    response = client.post(
        "/auth/simple_token",
        data={
            "username": "email@myecl.fr",
            "password": "invalid_password",
        },
    )
    assert response.status_code == 401
    json = response.json()
    assert json["detail"] == "Incorrect login or password"


def test_get_authorize_page(client: TestClient):
    code_challenge = "ws9GS3kBIFwDfNghvEk7GRlDvbUkSmZen8q2R4v3lBU="  # base64.urlsafe_b64encode(hashlib.sha256("AntoineMonBelAntoine".encode()).digest())

    response = client.get(
        "/auth/authorize",
        params={
            "client_id": "AppAuthClientWithPKCE",
            "redirect_uri": "http://127.0.0.1:8000/docs",
            "response_type": "code",
            "scope": "API openid",
            "state": "azerty",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302


def test_post_authorize_page(client: TestClient):
    code_challenge = "ws9GS3kBIFwDfNghvEk7GRlDvbUkSmZen8q2R4v3lBU="  # base64.urlsafe_b64encode(hashlib.sha256("AntoineMonBelAntoine".encode()).digest())

    response = client.post(
        "/auth/authorize",
        data={
            "client_id": "AppAuthClientWithPKCE",
            "redirect_uri": "http://127.0.0.1:8000/docs",
            "response_type": "code",
            "scope": "API openid",
            "state": "azerty",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302


def test_authorization_code_flow_PKCE(client: TestClient, auth_token: str) -> None:
    code_verifier = "AntoineMonBelAntoine"
    code_challenge = "ws9GS3kBIFwDfNghvEk7GRlDvbUkSmZen8q2R4v3lBU="  # base64.urlsafe_b64encode(hashlib.sha256("AntoineMonBelAntoine".encode()).digest())

    data = {
        "client_id": "AppAuthClientWithPKCE",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    assert (url.path, query["state"][0]) == ("/docs", "azerty")
    assert query["code"][0] is not None
    code = query["code"][0]

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "client_id": "AppAuthClientWithPKCE",
        "code_verifier": code_verifier,
    }

    response = client.post("/auth/token", data=data)
    assert response.status_code == 200
    json = response.json()

    assert json["access_token"] is not None
    assert json["token_type"] == "bearer"
    assert json["expires_in"] == 1800
    assert json["refresh_token"] is not None

    refresh_token = json["refresh_token"]
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "AppAuthClientWithPKCE",
    }
    response = client.post("/auth/token", data=data)

    assert response.status_code == 200
    json = response.json()
    assert json["refresh_token"] is not None

    used_refresh_token = refresh_token
    valid_refresh_token = json["refresh_token"]

    data = {
        "grant_type": "refresh_token",
        "refresh_token": used_refresh_token,
        "client_id": "AppAuthClientWithPKCE",
    }
    response = client.post("/auth/token", data=data)  # Try token reuse

    assert response.status_code == 400

    data = {
        "grant_type": "refresh_token",
        "refresh_token": valid_refresh_token,
        "client_id": "AppAuthClientWithPKCE",
    }
    response = client.post(
        "/auth/token",
        data=data,
    )  # Verify that the token has been revoked due to the reuse attempt

    assert response.status_code == 400


def test_refresh_token_can_not_be_used_by_another_client(
    client: TestClient,
    auth_token: str,
) -> None:
    # A refresh token issued to a client must not be usable by another client,
    # otherwise a client could use a public PKCE client to obtain scopes it is not allowed to have
    data = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302
    code = parse_qs(urlparse(response.headers["Location"]).query)["code"][0]

    response = client.post(
        "/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://127.0.0.1:8000/docs",
            "client_id": "AppAuthClientWithClientSecret",
            "client_secret": "secret",
        },
    )
    assert response.status_code == 200
    refresh_token = response.json()["refresh_token"]

    response = client.post(
        "/auth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "AppAuthClientWithPKCE",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_authorization_code_flow_secret(client: TestClient, auth_token: str) -> None:

    data = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    assert (url.path, query["state"][0]) == ("/docs", "azerty")
    assert query["code"][0] is not None
    code = query["code"][0]

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
    }

    response = client.post("/auth/token", data=data)
    assert response.status_code == 200
    json = response.json()

    assert json["access_token"] is not None
    assert json["token_type"] == "bearer"
    assert json["expires_in"] == 1800
    assert json["refresh_token"] is not None

    refresh_token = json["refresh_token"]
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
    }
    response = client.post("/auth/token", data=data)

    assert response.status_code == 200
    json = response.json()
    assert json["refresh_token"] is not None

    used_refresh_token = refresh_token
    valid_refresh_token = json["refresh_token"]

    data = {
        "grant_type": "refresh_token",
        "refresh_token": used_refresh_token,
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
    }
    response = client.post("/auth/token", data=data)  # Try token reuse

    assert response.status_code == 400

    data = {
        "grant_type": "refresh_token",
        "refresh_token": valid_refresh_token,
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
    }
    response = client.post(
        "/auth/token",
        data=data,
    )  # Verify that the token has been revoked due to the reuse attempt

    assert response.status_code == 400


def test_get_user_info(client: TestClient, auth_token: str) -> None:

    # We first need an access token to query user info endpoints #
    data = {
        "client_id": "AccountTypePermissionAuthClient",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    code = query["code"][0]

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "client_id": "AccountTypePermissionAuthClient",
        "client_secret": "secret",
    }

    response = client.post("/auth/token", data=data)
    assert response.status_code == 200
    json = response.json()

    access_token = json["access_token"]

    # Query user info endpoint #
    response = client.get(
        "/auth/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert response.status_code == 200, response.text
    json = response.json()

    assert json["name"] == user.full_name


def test_get_user_info_in_id_token(client: TestClient, auth_token: str) -> None:

    # We first need an access token to query user info endpoints #
    data = {
        "client_id": "AccountTypePermissionAuthClient",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    code = query["code"][0]

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "client_id": "AccountTypePermissionAuthClient",
        "client_secret": "secret",
    }

    response = client.post("/auth/token", data=data)
    assert response.status_code == 200
    response_json = response.json()

    id_token = response_json["id_token"]

    # In a real application we should verify the jws signature using the provided jwk
    # Here we will just make sure the content of the token contains user info without checking the token signature

    payload = id_token.split(".")[1]
    # The string needs to be correctly padded to be able to decode it.
    # See https://stackoverflow.com/a/49459036
    decoded_payload = base64.b64decode(payload.encode("utf-8") + b"==")
    json_payload = json.loads(decoded_payload)

    assert json_payload["email"] == user.email


# Invalid service configuration
def test_authorization_code_flow_with_invalid_client_id(
    client: TestClient,
    auth_token: str,
) -> None:

    data_with_invalid_client_id = {
        "client_id": "InvalidClientId",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.next_request is not None
    assert str(response.next_request.url).endswith(
        "calypsso/message?type=invalid_client_id",
    )


# Invalid service configuration
def test_authorization_code_flow_with_invalid_redirect_uri(
    client: TestClient,
    auth_token: str,
) -> None:

    data_with_invalid_client_id = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://invalid-redirect-uri",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.next_request is not None
    assert str(response.next_request.url).endswith(
        "calypsso/message?type=mismatching_redirect_uri",
    )


# Invalid service configuration
def test_authorization_code_flow_with_invalid_response_type(
    client: TestClient,
    auth_token: str,
) -> None:

    data_with_invalid_client_id = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "invalid_response_type",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    assert query["error"][0] == "unsupported_response_type"


# Invalid user response
def test_authorization_code_flow_with_invalid_auth_token(
    client: TestClient,
) -> None:
    auth_access_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiYWRtaW4iOnRydWUsImlhdCI6MTUxNjIzOTAyMn0.KMUFsIDTnFmyG3nMiGM6H9FNFUROf3wh7SmqJp-QV30"

    data_with_invalid_client_id = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_access_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302
    query = parse_qs(urlparse(response.headers["Location"]).query)
    assert query["error"] == ["access_denied"]
    assert query["error_description"] == ["Could not validate credentials"]
    assert query["state"] == ["azerty"]


def test_authorization_code_flow_with_token_without_auth_scope(
    client: TestClient,
) -> None:
    # An API access token should not allow to validate an authorization request
    data = {
        "client_id": "AppAuthClientWithClientSecret",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": access_token,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 302
    url = urlparse(response.headers["Location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "http://127.0.0.1:8000/docs"
    query = parse_qs(url.query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["azerty"]


# Valid user response
def test_authorization_code_flow_with_group_permission_and_user_member_of_an_allowed_group(
    client: TestClient,
    auth_token_of_an_allowed_group: str,
) -> None:
    # For an user that is a member of a required group #
    data_with_invalid_client_id = {
        "client_id": "GroupPermissionAuthClient",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token_of_an_allowed_group,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302

    url = urlparse(response.headers["Location"])
    query = parse_qs(url.query)
    assert (url.path, query["state"][0]) == ("/docs", "azerty")
    assert query["code"][0] != ""


def test_authorization_code_flow_with_group_permission_and_user_not_member_of_an_allowed_group(
    client: TestClient,
    auth_token_of_an_external: str,
) -> None:

    # For an user that is not a member of a required group #
    data_with_invalid_client_id = {
        "client_id": "GroupPermissionAuthClient",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token_of_an_external,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302


# def test_authorization_code_flow_with_auth_client_restricting_allowed_groups_and_user_not_member_of_an_allowed_group(
#     client: TestClient,
# ) -> None:
#     # For an user that is not a member of a required group #
#     data_with_invalid_client_id = {
#         "client_id": "RestrictingUsersGroupsAuthClient",
#         "client_secret": "secret",
#         "redirect_uri": "http://127.0.0.1:8000/docs",
#         "response_type": "code",
#         "scope": "API openid",
#         "state": "azerty",
#         "email": "external@myecl.fr",
#         "password": "azerty",
#     }
#     response = client.post(
#         "/auth/authorization-flow/authorize-validation",
#         data=data_with_invalid_client_id,
#         follow_redirects=False,
#     )
#     assert response.status_code == 302

#     assert response.next_request is not None
#     assert str(response.next_request.url).endswith(
#         "calypsso/message?type=user_not_member_of_allowed_group",
#     )


def test_authorization_code_flow_with_account_type_permission_and_wrong_account_type(
    client: TestClient,
    auth_token_of_an_external: str,
) -> None:

    # For an user that is not a member of a required group #
    data_with_invalid_client_id = {
        "client_id": "AccountTypePermissionAuthClient",
        "client_secret": "secret",
        "redirect_uri": "http://127.0.0.1:8000/docs",
        "response_type": "code",
        "scope": "API openid",
        "state": "azerty",
        "auth_access_token": auth_token_of_an_external,
    }
    response = client.post(
        "/auth/authorization-flow/authorize-validation",
        data=data_with_invalid_client_id,
        follow_redirects=False,
    )
    assert response.status_code == 302

    assert response.next_request is not None
    assert str(response.next_request.url).endswith(
        "calypsso/message?type=user_not_member_of_allowed_group",
    )


def test_token_introspection_unauthorized_for_auth_client_disallowing_introspection(
    client: TestClient,
):
    data = {
        "client_id": "BaseAuthClient",
        "client_secret": "secret",
        "token": access_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 401


def test_token_introspection_without_client_id(
    client: TestClient,
):
    data = {
        "client_secret": "secret",
        "token": access_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 401


def test_token_introspection_with_invalid_client_secret(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "invalid_secret",
        "token": access_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 401


def test_token_introspection_with_access_token(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": access_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is True


def test_token_introspection_with_access_token_and_auth_in_header(
    client: TestClient,
):
    data = {
        "token": access_token,
    }
    client_id = "TokenIntrospectionAuthClient"
    client_secret = "secret"
    basic_header = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    response = client.post(
        "/auth/introspect",
        data=data,
        headers={"Authorization": f"Basic {basic_header}"},
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is True


def test_token_introspection_with_an_expired_access_token(
    client: TestClient,
):
    expired_access_token = create_api_access_token(
        user,
        expires_delta=timedelta(seconds=-1),
    )
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": expired_access_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is False


def test_expired_access_token_returns_unauthorized(client: TestClient):
    expired_access_token = create_api_access_token(
        user,
        expires_delta=timedelta(seconds=-1),
    )

    response = client.get(
        "/users/me",
        headers={"Authorization": f"Bearer {expired_access_token}"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Token has expired"}
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_token_introspection_with_invalid_refresh_token(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": "InvalidRefreshToken",
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is False


def test_token_introspection_with_valid_refresh_token(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": valid_refresh_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is True


def test_token_introspection_with_expired_refresh_token(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": expired_refresh_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is False


def test_token_introspection_with_revoked_refresh_token(
    client: TestClient,
):
    data = {
        "client_id": "TokenIntrospectionAuthClient",
        "client_secret": "secret",
        "token": revoked_refresh_token,
    }
    response = client.post(
        "/auth/introspect",
        data=data,
    )
    assert response.status_code == 200
    json = response.json()

    assert json["active"] is False


def test_get_jwks_uri(
    client: TestClient,
) -> None:
    response = client.get(
        "/oidc/authorization-flow/jwks_uri",
    )
    assert response.status_code == 200
    json = response.json()
    assert len(json["keys"]) >= 1


def test_get_oauth_configuration(
    client: TestClient,
) -> None:
    response = client.get(
        "/.well-known/oauth-authorization-server",
    )
    assert response.status_code == 200
    json = response.json()
    assert json["issuer"] == "http://127.0.0.1:8000"


def test_get_oidc_configuration(
    client: TestClient,
) -> None:
    response = client.get(
        "/.well-known/openid-configuration",
    )
    assert response.status_code == 200
    json = response.json()
    assert json["issuer"] == "http://127.0.0.1:8000"
