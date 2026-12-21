import copy
import time
import traceback
import csv
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import List, Optional
from urllib.parse import urlparse

import jsonpatch
import requests
from authlib.integrations.django_client import OAuth
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache as django_cache
from django.db import models
from django.db.models import Count
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import pgettext_lazy
from django.utils.timezone import now
from requests.exceptions import HTTPError
from urllib3.util.retry import Retry

from .decorators import cache_with_first_arg
from .placeholders import is_placeholder


class QsRetry(Retry):
    """
    Retry that uses Retry-After, or 5 seconds, or 5 seconds if X-Database-Lag >= 5.
    """

    def get_retry_after(self, response):
        retry_after = response.headers.get('Retry-After')
        db_lag = response.headers.get('X-Database-Lag')
        if retry_after:
            logger.info(f"request at {response.url} | Retry-After header: {retry_after}")
        if db_lag:
            logger.info(f"request at {response.url} | X-Database-Lag header: {db_lag}")
        # urllib3 HTTPResponse (status) and requests.Response (status_code)
        status = getattr(response, 'status', getattr(response, 'status_code', None))
        # 1. Retry-After
        if retry_after:
            try:
                retry_after = int(retry_after)
            except (TypeError, ValueError):
                retry_after = 5
            if retry_after > 300:
                logger.warning(f"request at {response.url} | Retry-After bigger than 5 minutes: {retry_after}")
            return retry_after
        # 2. status 429 defaults to 5 seconds
        if status == 429:
            return 5
        # 3. if X-Database-Lag > 5 use 5 seconds
        if db_lag:
            try:
                if int(db_lag) >= 5:
                    return 5
            except (TypeError, ValueError):
                pass
        return super().get_retry_after(response)

from .exceptions import (
    ApiException,
    EntityTypeNotImplemented,
    InvalidPropertyValueType,
    LastCouldNotBeEvaluated,
    NonexistantPropertyOrNoDataType,
    NoQualifiers,
    NoReferenceParts,
    NoStatementsForThatProperty,
    NoStatementsWithThatValue,
    NoStatementsWithThatId,
    NoValueTypeForThisDataType,
    PlaceholderCouldNotBeEvaluated,
    ServerError,
    UnauthorizedToken,
    UserError,
)

logger = logging.getLogger("qsts3")

oauth = OAuth()
oauth.register(
    name="mediawiki",
    client_id=settings.OAUTH_CLIENT_ID,
    client_secret=settings.OAUTH_CLIENT_SECRET,
    access_token_url=settings.OAUTH_ACCESS_TOKEN_URL,
    authorize_url=settings.OAUTH_AUTHORIZATION_URL,
)


def get_default_wikibase():
    wikibase = Wikibase.objects.first()

    if not wikibase:
        parsed_root_enpoint = urlparse(settings.DEFAULT_WIKIBASE_URL)
        default_wikibase_url = f"{parsed_root_enpoint.scheme}://{parsed_root_enpoint.netloc}"
        wikibase, _ = Wikibase.objects.get_or_create(url=default_wikibase_url)
    return wikibase


def unix_timestamp_to_datetime(expires_at_oauth: int):
    return datetime.fromtimestamp(expires_at_oauth, UTC)


class Client:
    TIMEOUT = (10, 40) # connect, read

    def __init__(self, token: "Token", wikibase: "Wikibase"):
        retries = QsRetry(
            total=10,
            backoff_factor=5,
            backoff_max=30,
            respect_retry_after_header=True,
            status_forcelist=[429],
            allowed_methods=["GET", "POST", "PATCH", "DELETE"],
        )
        adapter = requests.adapters.HTTPAdapter(max_retries=retries)

        self.token = token
        self.value_type_cache = {}
        self.labels_cache = {}
        self.wikibase = wikibase
        self.session = requests.Session()

        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    @property
    def rest_endpoint_url(self):
        return self.wikibase.rest_endpoint_url

    @property
    def oauth_profile_endpoint(self):
        return settings.OAUTH_PROFILE_URL

    @property
    def wikibase_v1_endpoint(self):
        return self.wikibase.v1_endpoint

    @property
    def action_api_url(self):
        return self.wikibase.api_endpoint

    def __str__(self):
        return "API Client with token [redacted]"

    # ---
    # Utilities
    # ----

    def headers(self):
        return {
            "User-Agent": "QuickStatements 3.0",
            "Authorization": f"Bearer {self.token.value}",
            "Content-Type": "application/json",
        }

    def get(self, url):
        logger.debug(f"Sending GET request at {url}")
        self.token.refresh_if_needed()

        response = self.session.get(url, headers=self.headers(), timeout=self.TIMEOUT)
        self.raise_for_status(response)
        return response

    def raise_for_status(self, response):
        status = response.status_code
        if status == 401:
            logger.warning(f"Unauthorized at {response.url}: {response.text}")
            raise UnauthorizedToken()
        if 400 <= status <= 499:
            j = response.json()
            raise UserError(status, j.get("code"), j.get("message"), j)
        if 500 <= status:
            j = response.json()
            raise ServerError(j)

    # ---
    # Auth
    # ---
    def get_profile(self):
        if not hasattr(self, "_profile"):
            self._profile = self.get(self.oauth_profile_endpoint).json()
        return self._profile

    def get_username(self):
        try:
            profile = self.get_profile()
            return profile["username"]
        except KeyError:
            raise ServerError(profile)

    def get_user_groups(self):
        profile = self.get_profile()
        return profile.get("groups", [])

    def get_is_autoconfirmed(self):
        if "autoconfirmed" in self.get_user_groups():
            return True

        try:
            username = self.get_username()
            if username in settings.WHITELISTED_USERS:
                return True
        except ServerError:
            pass

        return False

    def get_is_blocked(self):
        profile = self.get_profile()
        return profile.get("blocked", False)

    # ---
    # Wikibase utilities
    # ---
    def wikibase_url(self, endpoint):
        return f"{self.wikibase_v1_endpoint}{endpoint}"

    def wikibase_entity_url(self, entity_id, entity_endpoint):
        endpoint = Client.wikibase_entity_endpoint(entity_id, entity_endpoint)
        return self.wikibase_url(endpoint)

    def wikibase_request_wrapper(self, method, endpoint, body):
        """
        Sends a request to the Wikibase REST API, using the provided
        endpoint, method and json body.
        """
        kwargs = {
            "json": body,
            "headers": self.headers(),
            "timeout": self.TIMEOUT,
        }

        url = self.wikibase_url(endpoint)

        self.token.refresh_if_needed()

        logger.debug(f"{method} request at {url} | sending with body {body}")

        res = getattr(self.session, method.lower())(url, **kwargs)

        logger.debug(f"{method} request at {url} | response ({res.status_code}): {res.json()}")
        self.raise_for_status(res)

        if method.lower() in ("patch", "post"):
            # #maxlagissues
            # lightweight workaround to not send too many edits at once
            # this will cap the edit at ~86 edits per minute
            logger.debug(f"{method} request at {url} | PATCH or POST wait 0.7s...")
            time.sleep(0.7)

        return res.json()

    # ---
    # Wikibase GET/reading
    # ---

    @cache_with_first_arg("value_type_cache")
    def get_property_value_type(self, property_id):
        """
        Returns the expected value type of the property.

        Returns the value type as a string.

        Uses a dictionary attribute for caching.
        """
        endpoint = f"/entities/properties/{property_id}"

        try:
            res = self.wikibase_request_wrapper("get", endpoint, {})
            data_type = res["data_type"]
        except (KeyError, UserError):
            raise NonexistantPropertyOrNoDataType(property_id)
        except Exception as e:
            logger.error(f"Error while trying to get data type: {e}")
            traceback.print_exc()
            raise NonexistantPropertyOrNoDataType(property_id)

        try:
            value_type = self.data_type_to_value_type(data_type)
        except KeyError:
            raise NoValueTypeForThisDataType(property_id, data_type)

        return value_type

    def data_type_to_value_type(self, data_type):
        """
        Gets the associated value type for a property's data type.

        # Raises

        - `KeyError` if there is no associated value type.
        """
        key = self.wikibase_url("/property-data-types")

        # We are caching this so that we don't need to hit it every time.
        # We are using the global cache (django cache), instead of
        # local dictionaries like the other caches, because this is
        # equal to every client and it is unlikely to change between batches.
        if django_cache.get(key) is not None:
            mapper = django_cache.get(key)
        else:
            mapper = self.get_property_data_types()
            django_cache.set(key, mapper)

        return mapper[data_type]

    def verify_value_type(self, property_id, value_type):
        """
        Verifies if the value type of the property with `property_id` matches `value_type`.

        If not, raises `InvalidPropertyValueType`.

        Value types "somevalue" and "novalue" are allowed for every property.
        """
        if value_type not in ["somevalue", "novalue"]:
            needed = self.get_property_value_type(property_id)
            if needed != value_type:
                raise InvalidPropertyValueType(property_id, value_type, needed)

    def get_property_data_types(self):
        """
        Returns a mapper of data types to value types
        from the Wikibase API.
        """
        url = self.wikibase_url("/property-data-types")
        return self.get(url).json()

    def get_entity(self, entity_id):
        """
        Returns the entire entity json document.
        """
        url = self.wikibase_entity_url(entity_id, "")
        return self.get(url).json()

    @staticmethod
    def wikibase_entity_endpoint(entity_id, entity_endpoint=""):
        if entity_id.startswith("Q"):
            base = "/entities/items"
        elif entity_id.startswith("P"):
            base = "/entities/properties"
        elif entity_id.upper() == "LAST":
            raise LastCouldNotBeEvaluated()
        elif is_placeholder(entity_id):
            raise PlaceholderCouldNotBeEvaluated([entity_id])
        else:
            raise EntityTypeNotImplemented(entity_id)

        return f"{base}/{entity_id}{entity_endpoint}"


@dataclass
class CombiningState:
    """
    Utility class to manage state between combining commands.

    Saves the current entity json document and the previous
    commands that have altered it.
    """

    commands: List["BatchCommand"]
    entity: Optional[dict]

    @classmethod
    def empty(cls):
        return cls(commands=[], entity=None)


class TokenManager(models.Manager):
    def create_from_full_token(self, user, full_token):
        access_token = full_token["access_token"]
        refresh_token = full_token["refresh_token"]
        unix_timestamp = full_token["expires_at"]
        expires_at = unix_timestamp_to_datetime(unix_timestamp)

        return self.create(
            user=user,
            value=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )


class BatchQuerySet(models.QuerySet):
    def with_command_status_counts(self):
        def get_status_subquery(status):
            return Count("batchcommand", filter=Q(batchcommand__status=status))

        return self.annotate(
            total_error=get_status_subquery(BatchCommand.STATUS_ERROR),
            total_running=get_status_subquery(BatchCommand.STATUS_RUNNING),
            total_initial=get_status_subquery(BatchCommand.STATUS_INITIAL),
            total_done=get_status_subquery(BatchCommand.STATUS_DONE),
        )

    def for_send_batches(self):
        return self.filter(status=Batch.STATUS_INITIAL).order_by("id")

class Wikibase(models.Model):
    url = models.URLField(primary_key=True)
    description = models.TextField()
    identifier = models.SlugField(default="wikidata", unique=True)
    listing_order = models.PositiveSmallIntegerField(default=1)
    has_discussion_links = models.BooleanField(default=True)

    @property
    def rest_endpoint_url(self):
        return f"{self.url}/w/rest.php"

    @property
    def api_endpoint(self):
        return f"{self.url}/w/api.php"

    @property
    def oauth_token_endpoint(self):
        return f"{self.rest_endpoint_url}/oauth2/access_token"

    @property
    def oauth_profile_endpoint(self):
        return f"{self.rest_endpoint_url}/oauth2/resource/profile"

    @property
    def oauth_authorization_endpoint(self):
        return f"{self.rest_endpoint_url}/oauth2/authorize"

    @property
    def v1_endpoint(self):
        return f"{self.rest_endpoint_url}/wikibase/v1"

    class Meta:
        ordering = ("listing_order",)

    def __str__(self):
        return self.url


class Token(models.Model):
    """
    User OAuth tokens
    """

    user = models.ForeignKey(
        User,
        related_name="tokens",
        on_delete=models.CASCADE,
        blank=False,
        null=False,
    )
    # TODO: store this encrypted?
    value = models.TextField(blank=True, null=True)
    refresh_token = models.TextField(blank=True, null=True)
    expires_at = models.DateTimeField(blank=True, null=True)

    objects = TokenManager()

    def __str__(self):
        if hasattr(self, "user"):
            return f"Token for {self.user}: [redacted]"
        else:
            return "Anonymous token: [redacted]"

    def is_expired(self, buffer_minutes=5):
        """
        Checks if the access token is expired or
        will expire soon, using by default
        a 5 minute time buffer.

        If there is no `self.expires_at`, returns False,
        assuming the access token will never expire.
        """
        if not self.expires_at:
            return False
        soon = timezone.now() + timedelta(minutes=buffer_minutes)
        return self.expires_at <= soon

    def refresh_if_needed(self):
        """
        The OAuth access token token can expire.

        This will check if it's near expiration and
        make a call for a new one with the refresh token
        if necessary.
        """
        if self.is_expired() and self.refresh_token:
            self.refresh()

    def refresh(self):
        """
        Refreshes the current `Token` using its refresh token.
        """
        logger.debug(f"[{self}] Refreshing OAuth token...")

        try:
            new_token = oauth.mediawiki.fetch_access_token(
                grant_type="refresh_token", refresh_token=self.refresh_token
            )
            self.value = new_token["access_token"]
            self.refresh_token = new_token["refresh_token"]
            unix_timestamp = new_token["expires_at"]
            self.expires_at = unix_timestamp_to_datetime(unix_timestamp)
            self.save()
        except HTTPError:
            raise UnauthorizedToken()


class Batch(models.Model):
    """
    Represents a BATCH, containing multiple commands
    """

    STATUS_STOPPED = -2
    STATUS_BLOCKED = -1
    STATUS_PREVIEW = 0
    STATUS_INITIAL = 1
    STATUS_RUNNING = 2
    STATUS_DONE = 3

    STATUS_CHOICES = (
        (STATUS_STOPPED, pgettext_lazy("batch-py-status-stopped", "Stopped")),
        (STATUS_BLOCKED, pgettext_lazy("batch-py-status-blocked", "Blocked")),
        (STATUS_PREVIEW, pgettext_lazy("batch-py-status-preview", "Preview")),
        (STATUS_INITIAL, pgettext_lazy("batch-py-status-initial", "Initial")),
        (STATUS_RUNNING, pgettext_lazy("batch-py-status-running", "Running")),
        (STATUS_DONE, pgettext_lazy("batch-py-status-done", "Done")),
    )

    name = models.CharField(max_length=255, blank=False, null=False)
    user = models.CharField(max_length=128, blank=False, null=False, db_index=True)
    status = models.IntegerField(
        default=STATUS_INITIAL, choices=STATUS_CHOICES, null=False, db_index=True
    )
    message = models.TextField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    block_on_errors = models.BooleanField(default=False)
    combine_commands = models.BooleanField(default=False)
    wikibase = models.ForeignKey(Wikibase, default=get_default_wikibase, on_delete=models.CASCADE)

    objects = BatchQuerySet.as_manager()

    def __str__(self):
        return f"Batch #{self.pk}"

    class Meta:
        verbose_name = pgettext_lazy("batch-py-batch", "Batch")
        verbose_name_plural = pgettext_lazy("batch-py-batches", "Batches")

    def commands(self):
        return BatchCommand.objects.filter(batch=self).all().order_by("index")

    def run(self):
        """
        Sends all the batch commands to the Wikidata API. This method should not fail.
        Sets the batch status to BLOCKED when a command fails.
        """
        # Ignore when not INITIAL or RUNNING
        if not self.is_initial_or_running:
            return

        self.start()

        try:
            # FIXME: change Batch.user from username to real User objects
            token = Token.objects.get(user__username=self.user)
            client = Client(token=token, wikibase=self.wikibase)
            is_autoconfirmed = client.get_is_autoconfirmed()
        except (Token.DoesNotExist, UnauthorizedToken, ServerError):
            return self.block_no_token()
        if not is_autoconfirmed:
            return self.block_is_not_autoconfirmed()

        # TODO: if self.verify_value_types_before_running
        for command in self.commands().filter(value_type_verified=False).iterator():
            try:
                command.verify_value_types(client)
            except (InvalidPropertyValueType, NonexistantPropertyOrNoDataType):
                if self.block_on_errors:
                    return self.block_by(command)

        last_id = None
        placeholders = self.bound_placeholders()
        state = CombiningState.empty()
        commands = self.commands().exclude(status=BatchCommand.STATUS_DONE)

        iterator = commands.iterator()

        try:
            current = next(iterator)
            while current is not None:
                self.refresh_from_db()
                if self.is_stopped:
                    # The status changed, so we have to stop
                    return
                try:
                    upcoming = next(iterator)
                except StopIteration:
                    upcoming = None

                current.check_combination(state, upcoming, placeholders)
                current.update_last_id(last_id)
                current.resolve_placeholders_or_error(placeholders)
                current.run(client)

                if current.is_error_status() and self.block_on_errors:
                    return self.block_by(current)

                current.bind_placeholders(placeholders)
                state = current.final_combining_state
                if current.action == BatchCommand.ACTION_CREATE:
                    last_id = current.response_id
                elif current.is_entity_creation() and current.response_id:
                    # A combined creation is sent by the last command of the group
                    last_id = current.response_id

                current = upcoming

        except StopIteration:
            pass

        if self.commands().filter(status=BatchCommand.STATUS_INITIAL).exists():
            logger.warning(f"[{self}] finished running but still has init commands, restarting...")
            self.status = Batch.STATUS_INITIAL
            self.save()
            return
        self.finish()

    def bound_placeholders(self) -> dict:
        """
        Returns the placeholders already bound to entity ids, as {placeholder: entity_id}.

        Rebuilt from the finished create commands, so that
        restarting or rerunning a batch keeps the placeholders.
        """
        mapping = {}
        creations = self.commands().filter(
            status=BatchCommand.STATUS_DONE,
            operation__in=[
                BatchCommand.Operation.CREATE_ITEM,
                BatchCommand.Operation.CREATE_PROPERTY,
            ],
        )
        for command in creations:
            if command.placeholder and command.entity_id:
                mapping[command.placeholder] = command.entity_id
        return mapping

    def start(self):
        logger.debug(f"[{self}] running...")
        self.message = f"Batch started processing at {datetime.now()}"
        self.status = self.STATUS_RUNNING
        self.save()

    def finish(self):
        logger.info(f"[{self}] finished")
        self.message = f"Batch finished processing at {datetime.now()}"
        self.status = self.STATUS_DONE
        self.save()

    def stop(self):
        if not self.is_done:
            logger.info(f"[{self}] stop...")
            self.message = f"Batch stopped processing at {datetime.now()}"
            self.status = self.STATUS_STOPPED
            self.save()
        else:
            logger.warning(f"[{self}] user tried to stop but batch is done.")

    def restart(self):
        if self.is_stopped:
            logger.info(f"[{self}] restarting...")
            self.message = f"Batch restarted at {datetime.now()}"
            self.status = self.STATUS_INITIAL
            self.save()

    def rerun(self):
        if self.is_done_and_has_pending:
            logger.info(f"[{self}] rerunning...")
            commands = []
            for command in self.commands().exclude(status=BatchCommand.STATUS_DONE):
                command.status = BatchCommand.STATUS_INITIAL
                commands.append(command)
            BatchCommand.objects.bulk_update(commands, ["status"])
            self.message = f"Batch rerun at {datetime.now()}"
            self.status = self.STATUS_INITIAL
            self.save()

    def block_is_not_autoconfirmed(self):
        logger.warning(f"[{self}] blocked, the user {self.user} is not autoconfirmed")
        message = "The user is not an autoconfirmed user."
        self.block_with_message(message)

    def block_no_token(self):
        logger.error(f"[{self}] blocked, we don't have a valid token for the user {self.user}")
        message = "We don't have a valid API token for the user"
        self.block_with_message(message)

    def block_by(self, command):
        logger.warning(f"[{self}] blocked by {command}")
        message = f"blocked by command {command.index}"
        self.block_with_message(message)

    def block_with_message(self, message):
        self.message = message
        self.status = self.STATUS_BLOCKED
        self.save()

    def previous_batches_to_run(self):
        """
        Batches that will run before this one
        """
        return Batch.objects.for_send_batches().filter(user=self.user, id__lt=self.id)

    @property
    def is_preview(self):
        return self.status == Batch.STATUS_PREVIEW

    @property
    def is_running(self):
        return self.status == Batch.STATUS_RUNNING

    @property
    def is_stopped(self):
        return self.status == Batch.STATUS_STOPPED

    @property
    def is_initial(self):
        return self.status == Batch.STATUS_INITIAL

    @property
    def is_initial_or_running(self):
        return self.is_initial or self.is_running

    @property
    def is_preview_initial_or_running(self):
        return self.is_preview or self.is_initial or self.is_running

    @property
    def is_done(self):
        return self.status == Batch.STATUS_DONE

    @property
    def has_pending_commands(self):
        return self.commands().exclude(status=BatchCommand.STATUS_DONE).exists()

    @property
    def is_done_and_has_pending(self):
        return self.is_done and self.has_pending_commands

    @property
    def status_info(self):
        return {
            self.STATUS_STOPPED: "stopped",
            self.STATUS_BLOCKED: "blocked",
            self.STATUS_PREVIEW: "preview",
            self.STATUS_INITIAL: "initial",
            self.STATUS_RUNNING: "running",
            self.STATUS_DONE: "done",
        }.get(self.status, "").upper()

    @property
    def eta(self):
        if self.estimated_runtime is None:
            return None
        return timezone.now() + timedelta(seconds=self.estimated_runtime_total)

    @property
    def estimated_runtime_total(self):
        """
        Estimated time in seconds to finish adding times for previous batches of this user
        """
        if self.estimated_runtime is None:
            return None
        previous = self.previous_batches_to_run()
        previous_runtimes = sum([b.estimated_runtime or 0 for b in previous])
        return self.estimated_runtime + previous_runtimes

    @property
    def estimated_runtime(self):
        """
        Individual estimated time to finish in seconds
        """
        if self.status in [Batch.STATUS_STOPPED, Batch.STATUS_BLOCKED]:
            return None

        # We will calculate the ETA by averaging how many requests we
        # can make per second, divided by the total number of commands
        # this user has on the queue.
        RATE_LIMIT_PER_MINUTE = 90
        MAX_REQUESTS_PER_SECOND = RATE_LIMIT_PER_MINUTE / 60

        total_pending = self.commands().filter(status=BatchCommand.STATUS_INITIAL).count()

        return math.ceil(total_pending / MAX_REQUESTS_PER_SECOND)

    # ------
    # REPORT
    # ------

    def write_report(self, csvfile):
        """
        Uses `csvfile` as the csv writer's file to write the batch report.
        """
        writer = csv.writer(csvfile)
        writer.writerow(
            [
                "batch_id",
                "index",
                "operation",
                "status",
                "error",
                "message",
                "entity_id",
                "raw_input",
            ]
        )
        for cmd in self.commands():
            writer.writerow(
                [
                    self.pk,
                    cmd.index,
                    cmd.operation,
                    cmd.get_status_display(),
                    cmd.error,
                    cmd.message,
                    cmd.entity_id,
                    cmd.raw.replace("\t", "|"),  # tabs are weird in csv
                ]
            )

    # ------
    # Utility, probably should be moved to a BatchManager
    # ------
    @classmethod
    def delete_old_previews(cls, username: str):
        """
        Delete batches in PREVIEW older than a week ago for this user.
        """
        a_week_ago = now() - timedelta(days=7)
        return cls.objects.filter(
            status=cls.STATUS_PREVIEW,
            user=username,
            created__lte=a_week_ago,
        ).delete()


class BatchCommand(models.Model):
    """
    Individual command from a batch
    """

    STATUS_ERROR = -1
    STATUS_INITIAL = 0
    STATUS_RUNNING = 1
    STATUS_DONE = 2

    STATUS_CHOICES = (
        (STATUS_ERROR, pgettext_lazy("batchcommand-py-status-error", "Error")),
        (STATUS_INITIAL, pgettext_lazy("batchcommand-py-status-initial", "Initial")),
        (STATUS_RUNNING, pgettext_lazy("batchcommand-py-status-running", "Running")),
        (STATUS_DONE, pgettext_lazy("batchcommand-py-status-done", "Done")),
    )

    ACTION_CREATE = 0
    ACTION_ADD = 1
    ACTION_REMOVE = 2
    ACTION_MERGE = 3

    ACTION_CHOICES = (
        (ACTION_CREATE, pgettext_lazy("batchcommand-py-action-create", "CREATE")),
        (ACTION_ADD, pgettext_lazy("batchcommand-py-action-add", "ADD")),
        (ACTION_REMOVE, pgettext_lazy("batchcommand-py-action-remove", "REMOVE")),
        (ACTION_MERGE, pgettext_lazy("batchcommand-py-action-merge", "MERGE")),
    )

    # -------
    # Identifier fields
    # -------
    batch = models.ForeignKey(Batch, null=False, on_delete=models.CASCADE)
    index = models.IntegerField()

    # -------
    # Datetime
    # -------
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    # -------
    # Parser fields
    # -------
    raw = models.TextField()
    json = models.JSONField()

    # -------
    # Operation/action fields
    # -------
    action = models.IntegerField(
        default=ACTION_CREATE, choices=ACTION_CHOICES, null=False, blank=False
    )
    user_summary = models.TextField(blank=True, null=True)

    class Operation(models.TextChoices):
        CREATE_ITEM = (
            "create_item",
            pgettext_lazy("batchcommand-py-operation-create-item", "Create item"),
        )
        CREATE_PROPERTY = (
            "create_property",
            pgettext_lazy("batchcommand-py-operation-create-property", "Create property"),
        )
        #
        SET_STATEMENT = (
            "set_statement",
            pgettext_lazy("batchcommand-py-operation-set-statement", "Set statement"),
        )
        CREATE_STATEMENT = (
            "create_statement",
            pgettext_lazy("batchcommand-py-operation-create-statement", "Create statement"),
        )
        #
        SWITCH_STATEMENT_VALUE = (
            "switch_statement_value",
            pgettext_lazy("batchcommand-py-operation-switch-statement-value", "Switch statement value"),
        )
        SWITCH_STATEMENT_PROPERTY = (
            "switch_statement_property",
            pgettext_lazy("batchcommand-py-operation-switch-statement-property", "Switch statement property"),
        )
        SWITCH_STATEMENT_PROPERTY_AND_VALUE = (
            "switch_statement_property_value",
            pgettext_lazy("batchcommand-py-operation-switch-statement-property-and-value", "Switch statement property and value"),
        )
        REMOVE_STATEMENT_BY_ID = (
            "remove_statement_by_id",
            pgettext_lazy(
                "batchcommand-py-operation-remove-statement-by-id",
                "Remove statement by id",
            ),
        )
        REMOVE_STATEMENT_BY_VALUE = (
            "remove_statement_by_value",
            pgettext_lazy(
                "batchcommand-py-operation-remove-statement-by-value",
                "Remove statement by value",
            ),
        )
        #
        REMOVE_QUALIFIER = (
            "remove_qualifier",
            pgettext_lazy("batchcommand-py-operation-remove-qualifier", "Remove qualifier"),
        )
        REMOVE_REFERENCE = (
            "remove_reference",
            pgettext_lazy("batchcommand-py-operation-remove-reference", "Remove reference"),
        )
        REMOVE_REFERENCE_BLOCK = (
            "remove_reference_block",
            pgettext_lazy("batchcommand-py-operation-remove-reference-block", "Remove reference block"),
        )
        #
        SET_SITELINK = (
            "set_sitelink",
            pgettext_lazy("batchcommand-py-operation-set-sitelink", "Set sitelink"),
        )
        SET_LABEL = (
            "set_label",
            pgettext_lazy("batchcommand-py-operation-set-label", "Set label"),
        )
        SET_DESCRIPTION = (
            "set_description",
            pgettext_lazy("batchcommand-py-operation-set-description", "Set description"),
        )
        #
        REMOVE_SITELINK = (
            "remove_sitelink",
            pgettext_lazy("batchcommand-py-operation-remove-sitelink", "Remove sitelink"),
        )
        REMOVE_LABEL = (
            "remove_label",
            pgettext_lazy("batchcommand-py-operation-remove-label", "Remove label"),
        )
        REMOVE_DESCRIPTION = (
            "remove_description",
            pgettext_lazy("batchcommand-py-operation-remove-description", "Remove description"),
        )
        #
        ADD_ALIAS = (
            "add_alias",
            pgettext_lazy("batchcommand-py-operation-add-alias", "Add alias"),
        )
        REMOVE_ALIAS = (
            "remove_alias",
            pgettext_lazy("batchcommand-py-operation-remove-alias", "Remove alias"),
        )

    operation = models.TextField(
        null=True,
        blank=True,
        choices=Operation,
    )

    # -------
    # Running fields
    # -------
    status = models.IntegerField(
        default=STATUS_INITIAL, choices=STATUS_CHOICES, null=False, db_index=True
    )
    value_type_verified = models.BooleanField(default=False)

    # -------
    # Post-running fields
    # -------
    message = models.TextField(blank=True, null=True)
    response_id = models.CharField(max_length=48, null=True, blank=True)

    class Error(models.TextChoices):
        OP_NOT_IMPLEMENTED = (
            "op_not_implemented",
            pgettext_lazy("batchcommand-py-error-op-not-implemented", "Operation not implemented"),
        )
        NO_STATEMENTS_PROPERTY = (
            "no_statements_property",
            pgettext_lazy(
                "batchcommand-py-error-no-statements-property",
                "No statements for given property",
            ),
        )
        NO_STATEMENTS_VALUE = (
            "no_statements_value",
            pgettext_lazy(
                "batchcommand-py-error-no-statements-value",
                "No statements with given value",
            ),
        )
        NO_QUALIIFERS = (
            "no_qualifiers",
            pgettext_lazy("batchcommand-py-error-no-qualifiers", "No qualifiers with given value"),
        )
        NO_REFERENCE_PARTS = (
            "no_reference_parts",
            pgettext_lazy(
                "batchcommand-py-error-no-reference-parts",
                "No reference parts with given value",
            ),
        )
        SITELINK_INVALID = (
            "sitelink_invalid",
            pgettext_lazy("batchcommand-py-error-sitelink-invalid", "The sitelink id is invalid"),
        )
        COMBINING_COMMAND_FAILED = (
            "combining_failed",
            pgettext_lazy("batchcommand-py-error-combining-failed", "The next command failed"),
        )
        API_USER_ERROR = (
            "api_user_error",
            pgettext_lazy("batchcommand-py-error-api-user-error", "API returned a User error"),
        )
        API_SERVER_ERROR = (
            "api_server_error",
            pgettext_lazy("batchcommand-py-error-api-server-error", "API returned a server error"),
        )
        LAST_NOT_EVALUATED = (
            "last_not_evaluated",
            pgettext_lazy(
                "batchcommand-py-error-last-not-evaluated",
                "LAST could not be evaluated.",
            ),
        )
        PLACEHOLDER_NOT_EVALUATED = (
            "placeholder_not_evaluated",
            pgettext_lazy(
                "batchcommand-py-error-placeholder-not-evaluated",
                "Placeholder could not be evaluated.",
            ),
        )

    error = models.TextField(
        null=True,
        blank=True,
        choices=Error,
    )

    # -----------------
    # Meta
    # -----------------

    class Meta:
        verbose_name = pgettext_lazy("batchcommand-py-batchcommand", "Batch Command")
        verbose_name_plural = pgettext_lazy("batchcommand-py-batchcommands", "Batch Commands")
        indexes = [
            models.Index(fields=["batch", "index"]),
            models.Index(fields=["batch", "status"]),
        ]
        ordering = ("batch", "index")

    def __str__(self):
        return f"Batch #{self.batch_id} Command #{self.pk} ##{self.index}"

    # -----------------
    # Status-changing methods
    # -----------------

    def start(self):
        logger.debug(f"[{self}] running...")
        self.status = BatchCommand.STATUS_RUNNING
        self.save()

    def finish(self):
        logger.info(f"[{self}] finished")
        self.status = BatchCommand.STATUS_DONE
        if self.is_entity_creation():
            self.set_entity_id(self.response_id)
        self.save()
        self.propagate_to_previous_commands()

    def error_with_value(self, value: Error, message: str = None):
        self.error = value
        if message is not None:
            self.error_with_message(message)
        else:
            self.error_with_message(value.label)

    def error_with_exception(self, exception: Exception):
        message = getattr(exception, "message", str(exception))
        traceback.print_exc()
        self.error_with_message(message)

    def error_with_message(self, message):
        logger.error(f"[{self}] error: {message}")
        self.message = message
        self.status = BatchCommand.STATUS_ERROR
        self.save()
        self.propagate_to_previous_commands()

    def propagate_to_previous_commands(self):
        for cmd in getattr(self, "previous_commands", []):
            logger.debug(f"[{self}] propagating to [{cmd}]")
            cmd.status = self.status
            if self.is_error_status():
                cmd.error = self.Error.COMBINING_COMMAND_FAILED
                cmd.message = cmd.error.label
            elif cmd.is_entity_creation():
                cmd.set_entity_id(self.entity_id)
            cmd.save()

    # -----------------
    # Entity id methods
    # -----------------

    @property
    def entity_info(self):
        entity_id = self.entity_id
        return f"[{entity_id}]" if entity_id else ""

    @property
    def entity_id(self):
        item = self.json.get("item", None)
        if item:
            return item
        return self.json.get("entity", {}).get("id", None)

    def set_entity_id(self, value):
        if "item" in self.json:
            self.json["item"] = value
        else:
            self.json.setdefault("entity", {})
            self.json["entity"]["id"] = value

    def entity_url(self):
        entity_id = self.entity_id
        base = self.batch.wikibase.url
        if entity_id and entity_id != "LAST" and not is_placeholder(entity_id):
            return f"{base}/entity/{entity_id}"
        else:
            return ""

    # -----------------
    # Statement id methods
    # -----------------

    @property
    def statement_id(self):
        return self.json.get("statement_id", None)

    # -----------------
    # Property methods
    # -----------------

    @property
    def status_info(self):
        return {
            self.STATUS_ERROR: "error",
            self.STATUS_INITIAL: "initial",
            self.STATUS_RUNNING: "running",
            self.STATUS_DONE: "done",
        }.get(self.status, "").upper()

    @property
    def action_info(self):
        return {
            self.ACTION_CREATE: "create",
            self.ACTION_ADD: "add",
            self.ACTION_REMOVE: "remove",
            self.ACTION_MERGE: "merge"
        }.get(self.action, "").upper()

    @property
    def language(self):
        return self.json.get("language", "")

    @property
    def sitelink(self):
        return self.json.get("site", "")

    @property
    def what(self):
        return self.json.get("what", "").upper()

    @property
    def property_data_type(self):
        return self.json.get("data", "").lower()

    @property
    def related_identifiers_set(self):
        """
        Returns the set of ids from entity/property/qualifiers related to this command
        """

        result = set()

        if self.entity_id is not None and self.entity_id != "LAST":
            result.add(self.entity_id)

        if self.prop is not None and self.prop != "":
            result.add(self.prop)

        if self.value_value is not None and self.value_type == "wikibase-entityid":
            result.add(self.value_value)

        for qual in self.qualifiers():
            property_id = qual.get("property")
            if property_id is not None:
                result.add(property_id)

            value = qual["value"]["value"]
            if (
                value is not None
                and isinstance(qual["value"], dict)
                and "type" in qual["value"]
                and qual["value"]["type"] == "wikibase-entityid"
            ):
                result.add(value)

        for ref in self.reference_parts():
            reference_id = ref.get("property")
            if reference_id is not None:
                result.add(reference_id)
            value = ref["value"]["value"]
            if (
                value is not None
                and isinstance(ref["value"], dict)
                and "type" in ref["value"]
                and ref["value"]["type"] == "wikibase-entityid"
            ):
                result.add(value)
        return {i for i in result if not is_placeholder(i)}

    @property
    def what_plural_lowercase(self):
        what = self.json.get("what")
        if what == "alias":
            return "aliases"
        elif what:
            return f"{what}s"

    @property
    def language_or_sitelink(self):
        return self.language if self.language else self.sitelink

    @property
    def prop(self):
        return self.json.get("property", "")

    @property
    def type(self):
        return self.json.get("type", "").upper()

    @property
    def value_dict(self):
        if not hasattr(self, "_value_dict"):
            self._value_dict = self.json.get("value") or {}
        return self._value_dict

    @property
    def value(self):
        return self.value_dict.get("value", "")

    @property
    def value_type(self):
        return self.value_dict.get("type", "")

    @property
    def value_value(self):
        return self.value_dict.get("value", "")

    def parser_value_to_api_value(self, parser_value):
        if parser_value["type"] in ["novalue", "somevalue"]:
            return {
                "type": parser_value["type"],
            }
        else:
            return {
                "type": "value",
                "content": parser_value["value"],
            }

    @property
    def statement_api_value(self):
        self.update_quantity_units_if_needed()
        return self.parser_value_to_api_value(self.json["value"])

    @property
    def statement_api_value_switch(self):
        self.update_quantity_units_if_needed()
        return self.parser_value_to_api_value(self.json["value_switch"])

    def update_quantity_units_if_needed(self):
        # TODO: maybe we can add this elsewhere,
        # because `statement_api_value` above is called a lot
        base = self.batch.wikibase.url.replace("https://", "http://")

        def update_unit(value):
            if (
                value["type"] == "quantity"
                and value["value"]["unit"] != "1"
                and base not in value["value"]["unit"]
            ):
                unit_id = value["value"]["unit"]
                full_unit = f"{base}/entity/Q{unit_id}"
                value["value"]["unit"] = full_unit

        update_unit(self.json["value"])

        if self.json.get("value_switch"):
            update_unit(self.json["value_switch"])

        for qual_ref in self.qualifiers() + self.reference_parts():
            update_unit(qual_ref["value"])

    def update_statement(self, st):
        st.setdefault("property", {"id": self.prop})
        st.setdefault("value", self.statement_api_value)
        quals, refs, rank = (
            self.qualifiers_for_api(),
            self.references_for_api(),
            self.statement_rank(),
        )

        if refs:
            st.setdefault("references", [])
            if not st["references"]:
                st["references"].extend(refs)
            else:
                # Frozenset to track parts alreafy in the statement
                existing_parts_sets = {
                    frozenset((part["property"]["id"], str(part["value"]["content"]))
                        for part in st_ref.get("parts", []))
                    for st_ref in st["references"]
                }

                for ref in refs:
                    # Check if reference is already in st["references"]
                    if ref in st["references"]:
                        continue

                    # Frozenset of parts in the current reference
                    ref_parts_set = frozenset(
                        (part["property"]["id"], str(part["value"]["content"]))
                        for part in ref.get("parts", []))

                    # Check if this parts combination already exists
                    if ref_parts_set not in existing_parts_sets:
                        st["references"].append(ref)
                        existing_parts_sets.add(ref_parts_set) # Non-duplicate insertion

        if quals:
            st.setdefault("qualifiers", [])
            st["qualifiers"].extend(quals)
        if rank:
            st["rank"] = rank

    def qualifiers_for_api(self):
        return [
            {
                "property": {"id": q["property"]},
                "value": self.parser_value_to_api_value(q["value"]),
            }
            for q in self.qualifiers()
        ]

    def references_for_api(self):
        all_refs = []
        for ref in self.references():
            fixed_parts = []
            for part in ref:
                fixed_parts.append(
                    {
                        "property": {"id": part["property"]},
                        "value": self.parser_value_to_api_value(part["value"]),
                    }
                )
            all_refs.append({"parts": fixed_parts})
        return all_refs

    def qualifiers(self):
        return self.json.get("qualifiers", [])

    def references(self):
        return self.json.get("references", [])

    def reference_parts(self):
        parts = []
        for ref in self.references():
            parts.extend(ref)
        return parts

    def statement_rank(self):
        return self.json.get("rank")

    def is_in_qualifiers(self, qualifier: dict):
        """
        Checks if a qualifier is contained within the command's qualifiers.
        """
        property_id = qualifier["property"]["id"]
        api_value = qualifier["value"]
        for q in self.qualifiers_for_api():
            if q["property"]["id"] == property_id and q["value"] == api_value:
                return True
        return False

    def is_part_in_references(self, reference_part: dict):
        """
        Checks if a reference part is contained within the command's references.
        """
        property_id = reference_part["property"]["id"]
        api_value = reference_part["value"]
        for r in self.references_for_api():
            for part in r.get("parts", []):
                if part["property"]["id"] == property_id and part["value"] == api_value:
                    return True
        return False

    # -----------------
    # verification methods
    # -----------------

    def is_add(self):
        return self.action == BatchCommand.ACTION_ADD

    def is_add_statement(self):
        return self.is_add() and self.what == "STATEMENT"

    def is_switch(self):
        return self.operation in (
            self.Operation.SWITCH_STATEMENT_VALUE,
            self.Operation.SWITCH_STATEMENT_PROPERTY,
            self.Operation.SWITCH_STATEMENT_PROPERTY_AND_VALUE,
        )

    def is_add_label_description_alias(self):
        return self.is_add() and self.what in ["DESCRIPTION", "LABEL", "ALIAS"]

    def is_remove(self):
        return self.action == BatchCommand.ACTION_REMOVE

    def is_add_or_remove_command(self):
        return self.action in [BatchCommand.ACTION_ADD, BatchCommand.ACTION_REMOVE]

    def is_merge_command(self):
        return self.action == BatchCommand.ACTION_MERGE

    def is_label_alias_description_command(self):
        return self.what in ["DESCRIPTION", "LABEL", "ALIAS"]

    def is_sitelink_command(self):
        return self.what == "SITELINK"

    def is_error_status(self):
        return self.status == BatchCommand.STATUS_ERROR

    def is_not_create_entity(self):
        return self.operation not in [self.Operation.CREATE_ITEM, self.Operation.CREATE_PROPERTY]

    def get_first_command_operation(self):
        first_command = self
        previous = getattr(self, "previous_commands", [])
        if len(previous) > 0:
            first_command = previous[-1]
        return first_command.operation

    def is_item_creation(self):
        operation = self.get_first_command_operation()
        return operation == self.Operation.CREATE_ITEM

    def is_property_creation(self):
        operation = self.get_first_command_operation()
        return operation == self.Operation.CREATE_PROPERTY

    def is_entity_creation(self):
        operation = self.get_first_command_operation()
        return operation in [self.Operation.CREATE_ITEM, self.Operation.CREATE_PROPERTY]

    # # -----------------
    # # LAST related methods
    # # -----------------

    def update_last_id(self, last_id=None):
        """
        Updates this command's entity id, if it's LAST, to the argument.
        """
        if self.entity_id == "LAST" and last_id is not None:
            self.set_entity_id(last_id)
            self.save()

    # -----------------
    # Placeholder related methods
    # -----------------

    @property
    def placeholder(self) -> Optional[str]:
        """
        The placeholder defined by this command, if it is a CREATE with a placeholder.
        """
        return self.json.get("placeholder")

    def _entity_value_dicts(self):
        """
        Yields the parser value dicts holding entity ids: the main value,
        the switched value, qualifier values and reference values.
        """
        candidates = [self.json.get("value"), self.json.get("value_switch")]
        candidates.extend(q.get("value") for q in self.json.get("qualifiers", []))
        for block in self.json.get("references", []):
            candidates.extend(part.get("value") for part in block)
        for value in candidates:
            if isinstance(value, dict) and value.get("type") == "wikibase-entityid":
                yield value

    def placeholders_used(self) -> List[str]:
        """
        Returns the placeholders this command refers to, in order and without repetition.
        """
        used = []
        if is_placeholder(self.entity_id):
            used.append(self.entity_id)
        for value in self._entity_value_dicts():
            if is_placeholder(value["value"]) and value["value"] not in used:
                used.append(value["value"])
        return used

    def unresolved_placeholders(self, mapping: dict, allowed_entity: Optional[str] = None):
        """
        Returns the placeholders that are not bound in `mapping`.

        `allowed_entity` is the placeholder of the entity that is being created
        by the current combining group: as the command's entity it does not
        need an id yet, since the whole group is sent as one creation.
        """
        unresolved = []
        for name in self.placeholders_used():
            if name in mapping:
                continue
            is_entity_being_created = name == allowed_entity and name == self.entity_id
            if is_entity_being_created and not any(
                v["value"] == name for v in self._entity_value_dicts()
            ):
                continue
            unresolved.append(name)
        return unresolved

    def resolve_placeholders(self, mapping: dict):
        """
        Replaces the placeholders with the bound entity ids and saves the command.

        Raises PlaceholderCouldNotBeEvaluated if any placeholder is not bound.
        """
        if not self.placeholders_used():
            return
        allowed = getattr(self, "_group_placeholder", None)
        unresolved = self.unresolved_placeholders(mapping, allowed)
        if unresolved:
            raise PlaceholderCouldNotBeEvaluated(unresolved)

        entity_id = self.entity_id
        if is_placeholder(entity_id) and entity_id in mapping:
            self.set_entity_id(mapping[entity_id])
        for value in self._entity_value_dicts():
            if is_placeholder(value["value"]):
                value["value"] = mapping[value["value"]]
        if hasattr(self, "_value_dict"):
            del self._value_dict
        self.save()

    def resolve_placeholders_or_error(self, mapping: dict):
        """
        Resolves the placeholders, setting the error status if it fails.
        """
        if self.status != BatchCommand.STATUS_INITIAL:
            return
        try:
            self.resolve_placeholders(mapping)
        except PlaceholderCouldNotBeEvaluated as e:
            label = str(self.Error.PLACEHOLDER_NOT_EVALUATED.label)
            names = ", ".join(e.placeholders)
            self.error_with_value(self.Error.PLACEHOLDER_NOT_EVALUATED, f"{label} {names}")

    def bind_placeholders(self, mapping: dict):
        """
        Adds the placeholders created by this command (or by the
        commands combined into it) to `mapping`, once they are done.
        """
        for command in [self, *getattr(self, "previous_commands", [])]:
            if (
                command.placeholder
                and command.status == BatchCommand.STATUS_DONE
                and command.entity_id
                and not is_placeholder(command.entity_id)
            ):
                mapping[command.placeholder] = command.entity_id

    # -----------------
    # Wikibase API basic methods
    # -----------------

    def run(self, client: Client):
        """
        Sends the command to the Wikibase API. This method should not raise exceptions.
        """
        # If we alredy have an error, just propagate backwards

        if self.status == BatchCommand.STATUS_ERROR:
            return self.propagate_to_previous_commands()

        # Ignore when not INITIAL
        if self.status != BatchCommand.STATUS_INITIAL:
            return

        self.start()

        try:
            self.verify_value_types(client)
            if self.can_combine_with_next:
                self.update_combining_state(client)
            else:
                response_json = self.send_to_api(client)
                try:
                    self.response_id = response_json.get("id")
                except AttributeError:
                    pass
                self.finish()
        except NotImplementedError:
            self.error_with_value(self.Error.OP_NOT_IMPLEMENTED)
        except NoStatementsForThatProperty:
            self.error_with_value(self.Error.NO_STATEMENTS_PROPERTY)
        except NoStatementsWithThatValue:
            self.error_with_value(self.Error.NO_STATEMENTS_VALUE)
        except NoQualifiers:
            self.error_with_value(self.Error.NO_QUALIIFERS)
        except NoReferenceParts:
            self.error_with_value(self.Error.NO_REFERENCE_PARTS)
        except LastCouldNotBeEvaluated:
            self.error_with_value(self.Error.LAST_NOT_EVALUATED)
        except PlaceholderCouldNotBeEvaluated as e:
            label = str(self.Error.PLACEHOLDER_NOT_EVALUATED.label)
            names = ", ".join(e.placeholders)
            self.error_with_value(self.Error.PLACEHOLDER_NOT_EVALUATED, f"{label} {names}")
        except UserError as e:
            if e.response_message == "Invalid path parameter: 'site_id'":
                self.error_with_value(self.Error.SITELINK_INVALID)
            else:
                self.error_with_value(self.Error.API_USER_ERROR, e.message)
        except ServerError as e:
            self.error_with_value(self.Error.API_SERVER_ERROR, e.message)
        except (ApiException, Exception) as e:
            self.error_with_exception(e)

    def edit_summary(self):
        """
        Returns the final edit summary.

        It joins the user supplied summary with
        the identification necessary for EditGroups.

        Also joins the summary from the previous combined commands.
        """
        summaries = [self.user_summary]
        summaries.extend([c.user_summary for c in getattr(self, "previous_commands", [])])
        combined = " | ".join([s for s in summaries[::-1] if bool(s)])
        editgroups = self.editgroups_summary()
        title = str(self.batch.name)
        summary_parts = [editgroups, title, combined]
        return ": ".join([s for s in summary_parts if len(s) > 0])

    def editgroups_summary(self):
        """
        Returns the EditGroups notice to put into the summary.
        """
        # Our regex for EditGroups:
        # ".*\[\[:toollabs:TOOLFORGE_TOOL_NAME/batch/(\d+)\|.*"
        tool = settings.TOOLFORGE_TOOL_NAME
        if tool is not None:
            batch_id = self.batch.id
            return f"QuickStatements 3.0 [[:toollabs:{tool}/batch/{batch_id}|batch #{batch_id}]]"
        else:
            return ""

    def operation_is_combinable(self):
        """
        Returns True for commands that work by modifying the entity's json,
        thus being combinable with future commands.
        """
        return self.operation in (
            self.Operation.CREATE_ITEM,
            self.Operation.SET_STATEMENT,
            self.Operation.CREATE_STATEMENT,
            self.Operation.CREATE_PROPERTY,
            self.Operation.SWITCH_STATEMENT_VALUE,
            self.Operation.SWITCH_STATEMENT_PROPERTY,
            self.Operation.SWITCH_STATEMENT_PROPERTY_AND_VALUE,
            self.Operation.REMOVE_STATEMENT_BY_VALUE,
            self.Operation.REMOVE_STATEMENT_BY_ID,
            self.Operation.REMOVE_QUALIFIER,
            self.Operation.REMOVE_REFERENCE,
            self.Operation.REMOVE_REFERENCE_BLOCK,
            self.Operation.ADD_ALIAS,
            self.Operation.SET_LABEL,
            self.Operation.SET_DESCRIPTION,
            self.Operation.SET_SITELINK,
            self.Operation.REMOVE_ALIAS,
            self.Operation.REMOVE_LABEL,
            self.Operation.REMOVE_DESCRIPTION,
            self.Operation.REMOVE_SITELINK,
        )

    @property
    def can_combine_with_next(self):
        """
        Defines if the command should just return the
        modified entity json, because connecting to the API
        will be done by the next command.
        """
        return getattr(self, "_can_combine_with_next", False)

    def check_combination(
        self,
        state: CombiningState,
        next: Optional["BatchCommand"],
        placeholders: Optional[dict] = None,
    ):
        """
        Caches the previous_entity_json as given, even if None.

        Checks combination with next command if available.

        `placeholders` are the placeholders already bound to entity ids.
        A command referring to a placeholder that is not bound yet,
        i.e. the entity being created by this group, is not combined,
        so that the entity is created first.
        """
        placeholders = placeholders or {}
        head = state.commands[-1] if state.commands else self
        self._group_placeholder = None if head.is_not_create_entity() else head.placeholder
        self._can_combine_with_next = (
            self.batch.combine_commands
            and self.operation_is_combinable()
            and next is not None
            and next.operation_is_combinable()
            and next.is_not_create_entity()
            and self.has_combinable_id_with(next)
            and not next.unresolved_placeholders(placeholders, self._group_placeholder)
        )
        self.previous_entity_json = state.entity
        self.previous_commands = state.commands

    def has_combinable_id_with(self, next: "BatchCommand"):
        """
        Returns True if `self` is CREATE_ITEM or CREATE_PROPERTY and `next`
        has LAST as entity id, or if both have the same entity id.
        """
        group_placeholder = getattr(self, "_group_placeholder", None)

        def key(entity_id):
            # Inside a group started by `CREATE {A}`, `{A}` and LAST are the same entity
            if group_placeholder is not None and entity_id == group_placeholder:
                return "LAST"
            return entity_id

        create_operations = [self.Operation.CREATE_ITEM, self.Operation.CREATE_PROPERTY]
        return (self.operation in create_operations and key(next.entity_id) == "LAST") or (
            key(self.entity_id) == key(next.entity_id)
        )

    def update_combining_state(self, client: Client):
        """
        Updates the combining state, appending itself
        as a command and updating the current entity json
        with the command's modifications.
        """
        commands = [self, *getattr(self, "previous_commands", [])]
        entity = self.get_final_entity_json(client)
        self._final_combining_state = CombiningState(
            commands=commands,
            entity=entity,
        )
        logger.debug(f"[{self}] combined with next")

    @property
    def final_combining_state(self):
        return getattr(self, "_final_combining_state", CombiningState.empty())

    def get_original_entity_json(self, client: Client):
        """
        Returns the original entity json.

        Used for calculating the final patch send to the API.

        If the command has no previous_entity_json, will use this
        to save a copy into it, so that the get_previous_entity_json
        method does not have to call the API agian.
        """
        entity = client.get_entity(self.entity_id)
        if getattr(self, "previous_entity_json", None) is None:
            self.previous_entity_json = copy.deepcopy(entity)
        return entity

    def get_entity_or_empty_entity(self, client: Client):
        """
        Calls the API to get the entity json or returns
        an empty entity. Items for CREATE_ITEM and
        properties for CREATE_PROPERTY.
        """
        if self.operation == self.Operation.CREATE_ITEM:
            return {
                "type": "item",
                "labels": {},
                "descriptions": {},
                "aliases": {},
                "statements": {},
                "sitelinks": {},
                "id": None,
            }
        elif self.operation == self.Operation.CREATE_PROPERTY:
            return {
                "type": "property",
                "data_type": self.property_data_type,
                "labels": {},
                "descriptions": {},
                "aliases": {},
                "statements": {},
                "id": None,
            }
        else:
            if self.entity_id == "LAST":
                raise LastCouldNotBeEvaluated()
            if is_placeholder(self.entity_id):
                raise PlaceholderCouldNotBeEvaluated([self.entity_id])
            return client.get_entity(self.entity_id)

    def get_previous_entity_json(self, client: Client):
        """
        Returns the previous entity json. Has cache.

        Used for calculating the final entity json to pass along
        to the next command.
        """
        cached = getattr(self, "previous_entity_json", None)
        entity = cached if cached else self.get_entity_or_empty_entity(client)
        return entity

    def get_final_entity_json(self, client: Client) -> dict:
        """
        Returns the final entity json, applying the operations.
        """
        entity = self.get_previous_entity_json(client)
        self.update_entity_json(entity)
        return entity

    def update_entity_json(self, entity: dict):
        """
        Modifies the entity json in-place.
        """
        if self.operation in (
            self.Operation.SET_STATEMENT,
            self.Operation.CREATE_STATEMENT,
        ):
            self._update_entity_statements(entity)
        elif self.operation == self.Operation.REMOVE_STATEMENT_BY_VALUE:
            self._remove_entity_statement(entity)
        elif self.operation == self.Operation.REMOVE_STATEMENT_BY_ID:
            self._remove_statement_by_id(entity)
        elif self.operation == self.Operation.SWITCH_STATEMENT_VALUE:
            self._switch_statement_value(entity)
        elif self.operation == self.Operation.SWITCH_STATEMENT_PROPERTY:
            self._switch_statement_property(entity)
        elif self.operation == self.Operation.SWITCH_STATEMENT_PROPERTY_AND_VALUE:
            self._switch_statement_property_and_value(entity)
        elif self.operation in (self.Operation.ADD_ALIAS, self.Operation.REMOVE_ALIAS):
            self._update_entity_aliases(entity)
        elif self.operation in (
            self.Operation.REMOVE_QUALIFIER,
            self.Operation.REMOVE_REFERENCE,
            self.Operation.REMOVE_REFERENCE_BLOCK,
        ):
            self._remove_qualifier_or_reference(entity)
        elif self.operation == self.Operation.SET_SITELINK:
            entity["sitelinks"][self.sitelink] = {"title": self.value_value}
        elif self.operation in (
            self.Operation.SET_LABEL,
            self.Operation.SET_DESCRIPTION,
        ):
            entity[self.what_plural_lowercase][self.language] = self.value_value
        elif self.operation in (
            self.Operation.REMOVE_LABEL,
            self.Operation.REMOVE_DESCRIPTION,
            self.Operation.REMOVE_SITELINK,
        ):
            # the "" is there to make the `pop` safe
            entity[self.what_plural_lowercase].pop(self.language_or_sitelink, "")

    def _get_statement(self, entity: dict) -> Optional[dict]:
        """
        Returns the statement that matches the command's value.

        Returns `None` if there is no matching statement.
        """
        statements = entity["statements"].setdefault(self.prop, [])
        for i, statement in enumerate(statements):
            if statement["value"] == self.statement_api_value:
                return statement
        return None

    def _get_statements(self, entity: dict) -> List[dict]:
        """
        Returns the statements that matches the command's value.

        Returns an empty list if there is no matching statement.
        """
        statements = entity["statements"].setdefault(self.prop, [])
        matching = []
        for i, statement in enumerate(statements):
            if statement["value"] == self.statement_api_value:
                matching.append(statement)
        return matching

    def _update_entity_statements(self, entity: dict):
        """
        Modifies the entity json statements in-place.

        If it's SET_STATEMENT, tries to get the current statement to edit it,
        creating if there is none.

        If it's CREATE_STATEMENT, always creates the statement
        """
        if self.operation == self.Operation.SET_STATEMENT:
            statement = self._get_statement(entity)
        if self.operation == self.Operation.CREATE_STATEMENT or statement is None:
            entity["statements"].setdefault(self.prop, [])
            entity["statements"][self.prop].append(dict())
            statement = entity["statements"][self.prop][-1]
        self.update_statement(statement)

    def _remove_qualifier_or_reference(self, entity: dict):
        """
        Removes a qualifier, a reference part or a reference block from the entity.
        """
        statements = self._get_statements(entity)
        found_qualifier = False
        found_ref_part = False
        for statement in statements:
            for i, qual in enumerate(statement.get("qualifiers", [])):
                if self.is_in_qualifiers(qual):
                    statement["qualifiers"].pop(i)
                    found_qualifier = True
                    break
            if found_qualifier:
                break
        for statement in statements:
            for i, ref in enumerate(statement.get("references", [])):
                for j, part in enumerate(ref["parts"]):
                    if self.is_part_in_references(part):
                        statement["references"][i]["parts"].pop(j)
                        found_ref_part = True
                        break
                if found_ref_part:
                    if self.operation == self.Operation.REMOVE_REFERENCE_BLOCK:
                        statement["references"].pop(i)
                    break
            if found_ref_part:
                break
        if not found_qualifier and len(self.qualifiers_for_api()) > 0:
            raise NoQualifiers()
        if not found_ref_part and len(self.references_for_api()) > 0:
            raise NoReferenceParts()

    def _remove_entity_statement(self, entity: dict):
        """
        Removes an entity statement with the command's value, in-place.
        """
        statements = entity["statements"].get(self.prop, [])
        if len(statements) == 0:
            raise NoStatementsForThatProperty(self.entity_id, self.prop)

        for i, statement in enumerate(statements):
            if statement["value"] == self.statement_api_value:
                return entity["statements"][self.prop].pop(i)
        raise NoStatementsWithThatValue(self.entity_id, self.prop, self.statement_api_value)

    def _remove_statement_by_id(self, entity: dict):
        """
        Removes an entity statement by command's statement id.
        """
        for prop in entity["statements"]:
            statements = entity["statements"].get(prop, [])
            for i, statement in enumerate(statements):
                # NOTE: it should be .get("id") because
                # new statements added by QS3 itself won't have ID
                if statement.get("id") == self.statement_id:
                    # TODO: update command with newly
                    # found information! to show it nicely
                    return entity["statements"][prop].pop(i)
        raise NoStatementsWithThatId(self.entity_id, self.statement_id)

    def _switch_statement_value(self, entity: dict):
        """
        Switches a statement value
        """
        statements = entity["statements"].get(self.prop, [])
        # TODO: this logic of getting the statement or raising erros could be refactored
        if len(statements) == 0:
            raise NoStatementsForThatProperty(self.entity_id, self.prop)
        for i, statement in enumerate(statements):
            if statement["value"] == self.statement_api_value:
                statement["value"] = self.statement_api_value_switch
                return
        raise NoStatementsWithThatValue(self.entity_id, self.prop, self.statement_api_value)

    def _switch_statement_property(self, entity: dict):
        """
        Switches a statement property
        """
        # TODO: refactor this out gradually and implement
        # it to other operations as well
        if self.statement_id:
            statement = self._remove_statement_by_id(entity)
        else:
            statement = self._remove_entity_statement(entity)
        if "id" in statement:
            statement.pop("id") # id is read-only and defined by wikibase
        new_prop = self.json["property_switch"]
        statement["property"] = {"id": new_prop}
        entity["statements"].setdefault(new_prop, [])
        entity["statements"][new_prop].append(statement)

    def _switch_statement_property_and_value(self, entity: dict):
        """
        Switches a statement property and value
        """
        statement = self._remove_entity_statement(entity)
        if "id" in statement:
            statement.pop("id") # id is read-only and defined by wikibase
        new_prop = self.json["property_switch"]
        statement["property"] = {"id": new_prop}
        statement["value"] = self.statement_api_value_switch
        entity["statements"].setdefault(new_prop, [])
        entity["statements"][new_prop].append(statement)

    def _update_entity_aliases(self, entity: dict):
        """
        Update the entity's aliases, adding or removing.
        """
        entity["aliases"].setdefault(self.language, [])
        aliases = entity["aliases"][self.language]
        if self.operation == self.Operation.ADD_ALIAS:
            for alias in self.value_value:
                if alias not in aliases:
                    aliases.append(alias)
        elif self.operation == self.Operation.REMOVE_ALIAS:
            new = [a for a in aliases if a not in self.value_value]
            if len(new) > 0:
                entity["aliases"][self.language] = new
            else:
                # It is not possible to leave a language with 0 aliases
                entity["aliases"].pop(self.language)

    def entity_patch(self, client: Client):
        """
        Calculates the entity json patch to send to the API.

        The cached entity json will be the baseline to work with,
        but the patch needs to be calculated using the original
        entity json, since that's what exists in the wikibase server.

        The json patch is a series of operations that tell the API
        how to modify the entity's json.
        """
        original = self.get_original_entity_json(client)
        entity = self.get_previous_entity_json(client)
        self.update_entity_json(entity)
        return jsonpatch.JsonPatch.from_diff(original, entity).patch

    # ----------------
    # REST API methods
    # ----------------

    def api_payload(self, client: Client):
        """
        Returns the data that is sent to the Wikibase API through the body.
        """
        if self.operation == self.Operation.CREATE_ITEM:
            return {"item": {}}
        if self.operation == self.Operation.CREATE_PROPERTY:
            return {"property": {"data_type": self.property_data_type}}
        if self.operation_is_combinable():
            if self.is_item_creation():
                return {"item": self.get_final_entity_json(client)}
            elif self.is_property_creation():
                return {"property": self.get_final_entity_json(client)}
            else:
                return {"patch": self.entity_patch(client)}
        return {}

    def api_body(self, client: Client):
        """
        Returns the final Wikibase API body.

        Joins the api payload with bot marking = True and the edit summary.
        """
        body = self.api_payload(client)
        body["bot"] = True
        body["comment"] = self.edit_summary()
        return body

    def send_to_api(self, client: Client) -> dict:
        """
        Sends the operation to the Wikibase REST API.

        # Raises

        - `NotImplementedError` if the operation
        is not implemented.
        """
        method, endpoint = self.operation_method_and_endpoint(client)
        body = self.api_body(client)
        return client.wikibase_request_wrapper(method, endpoint, body)

    # -----------------
    # Auxiliary methods for Wikibase API interaction
    # -----------------

    def operation_method_and_endpoint(self, client: Client):
        """
        Returns a tuple of HTTP method and the endpoint
        necessary for the operation.
        """
        if self.operation_is_combinable():
            if self.is_item_creation():
                return ("POST", "/entities/items")
            elif self.is_property_creation():
                return ("POST", "/entities/properties")
            else:
                return ("PATCH", Client.wikibase_entity_endpoint(self.entity_id))

    # -----------------
    # Value type verification
    # -----------------

    def verify_value_types(self, client: Client):
        """
        Checks if the supplied value type is allowed by the property's required value type.

        Makes that check for the statement and for qualifiers and references.

        It sets the status to ERROR if the value type is invalid, updates the message,
        and raises InvalidPropertyValueType.

        Only makes sense in commands that require value type verification
        (see self._should_verify_value_types)

        # Raises

        - InvalidPropertyValueType: when the value type is not valid.
        """
        if self.should_verify_value_types():
            try:
                for prop, value_type in self.property_and_value_types_to_verify():
                    client.verify_value_type(prop, value_type)
            except InvalidPropertyValueType as e:
                self.error_with_message(e.message)
                raise e

        self.value_type_verified = True
        self.save()

    def property_and_value_types_to_verify(self):
        """
        Returns a list of pairs of property and value types to verify.

        Obtains it from statement value, value_switch, qualifiers and references.
        """
        to_verify = []
        to_verify.append((self.prop, self.value_type))
        for q in self.qualifiers():
            to_verify.append((q["property"], q["value"]["type"]))
        for p in self.reference_parts():
            to_verify.append((p["property"], p["value"]["type"]))
        if self.json.get("value_switch"):
            to_verify.append((self.prop, self.json["value_switch"]["type"]))
        if self.json.get("property_switch"):
            to_verify.append((self.json["property_switch"], self.value_type))
        return to_verify

    def should_verify_value_types(self):
        """
        Checks if this command needs value type verification.

        1) It needs to be not verified yet, of course.

        2) It needs if it is of the following types/actions:

        - Statement addition
        - Statement value or property switch

        3) It is not matching by statement id. In this case,
        property and value are not known beforehand.
        """
        is_not_verified_yet = not self.value_type_verified
        is_needed_actions = self.is_add_statement() or self.is_switch()
        is_not_statement_id = not self.statement_id
        return is_not_verified_yet and is_needed_actions and is_not_statement_id
