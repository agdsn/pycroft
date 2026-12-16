from wtforms import Field
import logging
import traceback
import typing as t
from contextlib import contextmanager
from inspect import signature

from flask import flash, abort, make_response
from flask.typing import ResponseReturnValue

from pycroft.exc import PycroftException
from pycroft.lib.facilities import CentralNatRoomHostsException, CentralNatRoomResidentsException
from pycroft.lib.net import MacExistsException, SubnetFullException
from pycroft.lib.user_network import CentralNatRoomException, IPPoolExhaustedException
from pycroft.model.host import MulticastFlagException
from pycroft.model.types import InvalidMACAddressException


logger = logging.getLogger("web.exc")


class UnexpectedException(PycroftException):
    pass


def flash_handler(e: PycroftException) -> None:
    flash(exception_flash_message(e), "error")


ErrorHandler = t.Callable[[PycroftException], None]


def add_error_handler(field: Field, error: str) -> ErrorHandler:
    def _h(_err: PycroftException) -> None:
        field.errors = [*field.errors, error]
        return

    return _h


@contextmanager
def flash_and_wrap_errors(
    handler_map: dict[type[PycroftException], ErrorHandler] | None = None,
) -> t.Generator[None]:
    """Flash a message, roll back the session, and wrap unknown errors in a ``PycroftException``

    :param handler_map: specifies what to do with exception types.
        The default is to flash a message, but other actions may be desired instead
        (such as appending the error to a form).

    :raises PycroftException:
    """
    try:
        yield
    except PycroftException as e:
        handlers = handler_map or {}
        handler = next((h for type_, h in handlers.items() if isinstance(e, type_)), flash_handler)
        handler(e)
        raise
    except Exception as e:
        traceback.print_exc()
        logger.exception("Unexpected error when handling web response", stack_info=True)
        flash(f"Es ist ein unerwarteter Fehler aufgetreten: {e}", "error")
        raise UnexpectedException from e


ErrorHandlerMap = dict[type[PycroftException], ErrorHandler]


@contextmanager
# TODO rename to „wrap_errors“; `handle` suggests „I'll deal with everything“, which is incorrect
def abort_on_error(
    error_response: t.Callable[[], ResponseReturnValue] | ResponseReturnValue | None = None,
    handler_map: ErrorHandlerMap | None = None,
) -> t.Generator[None]:
    """Wraps errors as `PycroftErrors` and turns them into a flash message.

    Example:

        def default_response(): return render_template("template.html")

        with abort_on_error(error_response=default_response), session.begin_nested():
            ... # call some `lib` functions
        session.commit()

    :param error_response: if given, this will be called when a `PycroftException` is caught
        and the return value is used as the response via :py:function:`flask.abort`.
    :param handler_map: allows a custom handler for given exception types
        which will be applied instead of the flash message.
    """
    cm = flash_and_wrap_errors(handler_map)

    if error_response is None:
        with cm as n:
            yield n
        return

    try:
        with cm as n:
            yield n
    except PycroftException:
        # these shenanigans are necessary because a `ResponseReturnValue` can also be a callable,
        # see https://flask.palletsprojects.com/en/2.3.x/api/#flask.Flask.make_response
        _is_nullary_lambda = callable(error_response) and not signature(error_response).parameters
        resp: ResponseReturnValue | None
        if _is_nullary_lambda:
            resp = t.cast(t.Callable[[], ResponseReturnValue], error_response)()
        else:
            resp = t.cast(ResponseReturnValue | None, error_response)
        abort(make_response(resp))


def exception_flash_message(e: PycroftException) -> str:
    match e:
        case MacExistsException():
            return "Die MAC-Adresse ist bereits in Verwendung."
        case SubnetFullException():
            return "Das IP-Subnetz ist voll."
        case MulticastFlagException():
            return "Die MAC-Adresse enthält ein aktives Multicast-Bit."
        case InvalidMACAddressException():
            return "Die MAC-Adresse ist ungültig."
        case CentralNatRoomException():
            return "Räume mit zentralem NAT können keine Hosts enthalten."
        case CentralNatRoomResidentsException():
            return "Zentrales NAT ist nur in Räumen mit höchstens einem Bewohner möglich."
        case CentralNatRoomHostsException(hosts=hosts):
            names = ", ".join(f"{h.name or '<unbenannt>'} ({h.owner.name})" for h in hosts)
            return (
                f"Zentrales NAT ist nicht möglich, weil hier Hosts anderer Nutzer stehen: {names}."
            )
        case IPPoolExhaustedException(pool_type=pool_type):
            return f"In den IP-Pools vom Typ {pool_type} ist kein Block mehr frei."
        case _:
            logger.warning("No flash message known for exception type %s", type(e), exc_info=True)
            return f"Es ist ein Fehler aufgetreten: {e}"
