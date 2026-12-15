# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NamedTuple,
    Never,
    Protocol,
    Self,
    TypeVar,
    cast,
    dataclass_transform,
    get_args,
    get_origin,
    overload,
    override,
    runtime_checkable,
)

from pydantic import BaseModel, Field, GetCoreSchemaHandler, create_model
from pydantic_core import core_schema

from jmapy.models import Date
from jmapy.orm.filtering import FilterCondition, FilterOperator


def _to_camel(snake_str: str) -> str:
    words = snake_str.split("_")
    return words[0] + "".join(w.title() for w in words[1:])


@runtime_checkable
class Serializable(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


def utc_date(moment: dt.datetime) -> str:
    """
    Write `moment` as a JMAP UTCDate, such as 2026-10-30T12:00:00Z.

    That is in UTC, with a Z and no fraction of a second unless it has one (RFC
    8620, section 1.4). A naive datetime has no time zone to convert from.
    """
    if moment.tzinfo is None:
        msg = f"JMAP dates must be timezone-aware, '{moment}' is not"
        raise ValueError(msg)
    moment = moment.astimezone(dt.UTC)
    timespec = "microseconds" if moment.microsecond else "seconds"
    return moment.isoformat(timespec=timespec).removesuffix("+00:00") + "Z"


def date(moment: dt.datetime) -> str:
    """
    Write `moment` as a JMAP Date, such as 2026-10-30T13:00:00+01:00.

    That is at the offset from UTC it has, a Z for none, and with no fraction of
    a second unless it has one (RFC 8620, section 1.4). A naive datetime has no
    offset to write.
    """
    offset = moment.utcoffset()
    # In UTC, or naive, which utc_date refuses; or at an offset with seconds to
    # it, as local mean times have, which a Date can't say (RFC 3339, section 5.6).
    if not offset or offset % dt.timedelta(minutes=1):
        return utc_date(moment)
    timespec = "microseconds" if moment.microsecond else "seconds"
    return moment.isoformat(timespec=timespec)


def is_date(annotation: object) -> bool:
    """Tell whether a property's type is Date, or has it, as `Date | None` does."""
    if annotation == Date:
        return True
    parts = cast(
        "tuple[object, ...]",
        annotation if isinstance(annotation, tuple) else get_args(annotation),
    )
    return any(is_date(part) for part in parts)


def serialize_obj(  # pyright: ignore[reportAny]
    value: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    write_date: Callable[[dt.datetime], str] = utc_date,
) -> Any:  # noqa: ANN401
    """
    Write `value` as the JSON a request sends.

    A datetime is written by `write_date`: as a UTCDate, unless it is of a
    property whose type is Date (see `date`).
    """
    if isinstance(value, (str, int, float, bool, type(None), DEFAULT_ACCOUNT)):
        return value
    if isinstance(value, dt.datetime):
        return write_date(value)
    if isinstance(value, Serializable):
        # A filter's to_dict holds its values as they were given, datetimes too.
        return serialize_obj(value.to_dict(), write_date)  # pyright: ignore[reportAny]
    if isinstance(value, BaseModel):
        # By the names the server gives its fields, as an Account's in a Principal.
        return serialize_obj(value.model_dump(by_alias=True), write_date)  # pyright: ignore[reportAny]
    if isinstance(value, Mapping):
        return {
            serialize_obj(k): serialize_obj(v, write_date)
            for k, v in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    if isinstance(value, Iterable):
        return [serialize_obj(i, write_date) for i in value]

    msg = f"Unable to serialize type of '{value}'"
    raise ValueError(msg)


def bind_arg(key: str, value: Any, *, keep_none: bool = False) -> dict[str, Any]:  # noqa: ANN401  # pyright: ignore[reportAny]
    if value is None and not keep_none:
        return {}

    if getattr(value, "result_of", None):
        return {f"#{key}": serialize_obj(value)}

    return {key: serialize_obj(value)}


def json_ptr_escape(part: str) -> str:
    return part.replace("~", "~0").replace("/", "~1")


def _subpath(path: str, part: object) -> str:
    """Return the JSON pointer `path` gone on to the property `part`, escaped."""
    if not isinstance(part, str):
        # Nor go on forever, as Python would when iterating with __getitem__.
        msg = (
            f"A patch goes into an object by the name of a property, not {part!r}: "
            "it replaces an array whole (RFC 8620, section 5.3)"
        )
        raise TypeError(msg)
    return f"{path}/{json_ptr_escape(part)}"


@dataclass(frozen=True, slots=True)
class PatchPath:
    """
    A property inside another, as a /set patch names it: `Email.keywords["$seen"]`.

    A patch with it sets just that property, leaving the rest of the object as it
    is (RFC 8620, section 5.3). `path` is a JSON pointer, each part escaped (RFC
    6901). Subscript it to go further in, by the names the server gives.
    """

    path: str

    def __getitem__(self, part: str) -> "PatchPath":
        return PatchPath(_subpath(self.path, part))


class DEFAULT_ACCOUNT: ...  # noqa: N801


def _read(obj: object, attr_name: str, missing: object = None) -> Any:  # noqa: ANN401  # pyright: ignore[reportAny]
    """
    Read a property of `obj`, raising if it is unset.

    It is unset on an object made here and not given it, and on one from the server
    that left it out, as one does when not asked for it.
    """
    value = obj.__dict__.get(attr_name, missing)  # pyright: ignore[reportAny]
    if value is DataTypeMeta.UNSET or isinstance(value, DataTypeMeta.UNSET):
        msg = (
            "Accessing unset value. If this value was fetched, "
            "ensure this property was requested."
        )
        raise TypeError(msg)
    return value  # pyright: ignore[reportAny]


DEFAULT = DEFAULT_ACCOUNT()


type AnnotationLike[P] = type[P] | TypeVar | Annotated  # pyright: ignore[reportMissingTypeArgument]


class ReferenceBase[T, P]:
    path: str
    __ref_type__: AnnotationLike[P]

    def __init__(
        self,
        ref_type: AnnotationLike[P],
        result_of: str = "",
        method_name: str = "",
        path: str = "",
        attr_name: str = "",
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> None:
        self.nullable: bool = False
        self.result_of: str = result_of
        self.method_name: str = method_name
        self.path = path
        self.attr_name: str = attr_name or kwargs.get("alias", "")
        self.field_kwargs: dict[str, Any] = kwargs
        self.__ref_type__ = ref_type

    @override
    def __hash__(self) -> int:
        return hash(self.path)

    @override
    def __eq__(self, value: Any, /) -> FilterCondition:  # pyright: ignore[reportIncompatibleMethodOverride, reportAny]
        return FilterCondition(self.attr_name, value)

    def __contains__(self, item: object) -> Never:
        # Python turns what __contains__ returns into a bool, so `x in Type.field`
        # can't give a filter: a FilterCondition would only ever read as True.
        msg = (
            f"`{item!r} in` can't filter on {self.attr_name}, as Python makes its "
            "result a bool: write the filter as a FilterCondition instead"
        )
        raise TypeError(msg)

    @override
    def __ne__(self, value: Any, /) -> FilterOperator:  # pyright: ignore[reportIncompatibleMethodOverride, reportAny]
        return FilterOperator("NOT", [FilterCondition(self.attr_name, value)])

    def __set_name__(self, owner: type[Any], name: str) -> None:
        self.true_name: str = name  # pyright: ignore[reportUninitializedInstanceVariable]
        self.attr_name = self.attr_name or _to_camel(name)
        # The property as the server names it, which attr_name may set ("@type").
        self.path = "/" + json_ptr_escape(self.attr_name)
        if self.__ref_type__ is Self:
            self.__ref_type__ = owner

    def __set__(self, obj: T, value: P) -> None:
        obj.__dict__[self.attr_name] = value

    def to_dict(self) -> dict[str, str]:
        return {"resultOf": self.result_of, "name": self.method_name, "path": self.path}


class Reference[T, P](ReferenceBase[T, P]):
    @override
    def __hash__(self) -> int:
        return hash(self.path)

    def __getitem__(self, part: str) -> PatchPath:
        """Name the property `part` of this object, for a patch to set alone."""
        return PatchPath(_subpath(self.path, part))

    @overload
    def __get__(self, obj: None, objtype: type[T]) -> Self: ...
    @overload
    def __get__(self, obj: T, objtype: type[T] | None = None) -> P: ...
    def __get__(self, obj: T | None, objtype: type[T] | None = None) -> Self | P:
        if obj is None:
            call_id: str | None = getattr(objtype, "__call_id__", None)
            if not call_id:
                return self

            method_name = getattr(objtype, "__method_name__", "")
            path_prefix = getattr(objtype, "__path_prefix__", "")
            return self.__class__(
                self.__ref_type__,
                result_of=call_id,
                method_name=method_name,
                path=f"{path_prefix}{self.path}",
                attr_name=self.attr_name,
            )

        return _read(obj, self.attr_name)  # pyright: ignore[reportAny]


class NullReference[T, P](Reference[T, P]):
    def __init__(
        self,
        ref_type: AnnotationLike[P],
        result_of: str = "",
        method_name: str = "",
        path: str = "",
        attr_name: str = "",
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> None:
        super().__init__(
            ref_type,
            result_of=result_of,
            method_name=method_name,
            path=path,
            attr_name=attr_name,
            **kwargs,
        )
        self.nullable: bool = True

    @overload
    def __get__(self, obj: None, objtype: type[T]) -> Self: ...
    @overload
    def __get__(self, obj: T, objtype: type[T] | None = None) -> P | None: ...
    @override
    def __get__(self, obj: T | None, objtype: type[T] | None = None) -> Self | P | None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().__get__(obj, objtype)  # pyright: ignore[reportCallIssue, reportUnknownVariableType, reportArgumentType]

    # Type checkers take a field's constructor argument from __set__: None too.
    @override
    def __set__(self, obj: T, value: P | None) -> None:
        obj.__dict__[self.attr_name] = value


class BoundListReferenceAll[P]:
    """
    A reference into the items of a list in a result.

    That is all of them, `/list/*`, or one, `/ids/0`. Its attributes refer to a
    property of those items.
    """

    def __init__(
        self, ref_type: AnnotationLike[P], result_of: str, method_name: str, path: str
    ) -> None:
        self.result_of: str = result_of
        self.method_name: str = method_name
        self.path: str = path
        self.__ref_type__: AnnotationLike[P] = ref_type

    @override
    def __hash__(self) -> int:
        return hash(self.path)

    def to_dict(self) -> dict[str, str]:
        return {"resultOf": self.result_of, "name": self.method_name, "path": self.path}

    def __getattr__(self, name: str) -> Reference[Any, Any]:
        # Only for the items' properties, not what copy, pickle and the like look for.
        if name.startswith("_"):
            raise AttributeError(name)
        return Reference(
            self.__ref_type__,
            result_of=self.result_of,
            method_name=self.method_name,
            path=f"{self.path}/" + json_ptr_escape(_to_camel(name)),
            attr_name=name,
        )


class ListReference[T, P](ReferenceBase[T, list[P]]):
    @property
    def all(self) -> type[P]:
        """Refer to every item, so that `.all.id` is the id of each."""
        return BoundListReferenceAll(  # pyright: ignore[reportReturnType]
            self.__ref_type__, self.result_of, self.method_name, f"{self.path}/*"
        )

    @overload
    def __get__(self, obj: None, objtype: type[T]) -> Self: ...
    @overload
    def __get__(self, obj: T, objtype: type[T] | None = None) -> list[P]: ...
    def __get__(self, obj: T | None, objtype: type[T] | None = None) -> Self | list[P]:
        if obj is None:
            call_id: str | None = getattr(objtype, "__call_id__", None)
            if not call_id:
                return self
            method_name = getattr(objtype, "__method_name__", "")
            path_prefix = getattr(objtype, "__path_prefix__", "")

            return self.__class__(
                self.__ref_type__,
                result_of=call_id,
                method_name=method_name,
                path=f"{path_prefix}{self.path}",
                attr_name=self.attr_name,
            )

        value = _read(obj, self.attr_name, [])  # pyright: ignore[reportAny]

        if value is None and not self.nullable:
            msg = "Value not founded, but attribute is not nullable."
            raise ValueError(msg)
        return value  # pyright: ignore[reportReturnType]

    def __getitem__(self, key: int) -> type[P]:
        """Refer to the item at `key`, or to a property of it."""
        return BoundListReferenceAll(  # pyright: ignore[reportReturnType]
            self.__ref_type__, self.result_of, self.method_name, f"{self.path}/{key}"
        )


class NullListReference[T, P](ListReference[T, P]):
    def __init__(
        self,
        ref_type: AnnotationLike[P],
        result_of: str = "",
        method_name: str = "",
        path: str = "",
        attr_name: str = "",
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> None:
        super().__init__(
            ref_type,
            result_of=result_of,
            method_name=method_name,
            path=path,
            attr_name=attr_name,
            **kwargs,
        )
        self.nullable: bool = True

    @overload
    def __get__(self, obj: None, objtype: type[T]) -> Self: ...
    @overload
    def __get__(self, obj: T, objtype: type[T] | None = None) -> list[P] | None: ...

    @override
    def __get__(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, obj: T | None, objtype: type[T] | None = None
    ) -> Self | list[P] | None:
        return super().__get__(obj, objtype)  # pyright: ignore[reportCallIssue, reportUnknownVariableType, reportArgumentType]

    @override
    def __set__(self, obj: T, value: list[P] | None) -> None:
        obj.__dict__[self.attr_name] = value


class DictReference[T, K, V](ReferenceBase[T, dict[K, V]]):
    __ref_type__: tuple[type[K], type[V] | TypeVar]

    def __init__(
        self,
        ref_key: AnnotationLike[K],
        ref_value: AnnotationLike[V],
        result_of: str = "",
        method_name: str = "",
        path: str = "",
        attr_name: str = "",
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> None:
        super().__init__(
            (ref_key, ref_value),  # pyright: ignore[reportAny]
            result_of,
            method_name,
            path,
            attr_name,
            **kwargs,
        )

    @overload
    def __get__(self, obj: None, objtype: Any) -> Self: ...  # noqa: ANN401  # pyright: ignore[reportAny]

    @overload
    def __get__(self, obj: T, objtype: Any = None) -> dict[K, V]: ...  # noqa: ANN401  # pyright: ignore[reportAny]

    def __get__(self, obj: T | None, objtype: Any = None) -> Self | dict[K, V]:
        if obj is None:
            call_id = getattr(objtype, "__call_id__", None)  # pyright: ignore[reportAny]
            if not call_id:
                return self
            method_name = getattr(objtype, "__method_name__", "")  # pyright: ignore[reportAny]
            path_prefix = getattr(objtype, "__path_prefix__", "")  # pyright: ignore[reportAny]

            return self.__class__(
                *self.__ref_type__,
                result_of=call_id,  # pyright: ignore[reportAny]
                method_name=method_name,
                path=f"{path_prefix}{self.path}",
                attr_name=self.attr_name,
            )
        return _read(obj, self.attr_name, {})  # pyright: ignore[reportAny]

    def __getitem__(self, key: str) -> PatchPath:
        """Name the entry `key` of this map, for a patch to set or remove alone."""
        return PatchPath(_subpath(self.path, key))


class NullDictReference[T, K, P](DictReference[T, K, P]):
    def __init__(
        self,
        ref_key: AnnotationLike[K],
        ref_value: AnnotationLike[P],
        result_of: str = "",
        method_name: str = "",
        path: str = "",
        attr_name: str = "",
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> None:
        super().__init__(
            ref_key,
            ref_value,
            result_of=result_of,
            method_name=method_name,
            path=path,
            attr_name=attr_name,
            **kwargs,
        )
        self.nullable: bool = True

    @overload
    def __get__(self, obj: None, objtype: type[T]) -> Self: ...
    @overload
    def __get__(self, obj: T, objtype: type[T] | None = None) -> dict[K, P] | None: ...
    @override
    def __get__(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, obj: T | None, objtype: type[T] | None = None
    ) -> Self | dict[K, P] | None:
        return super().__get__(obj, objtype)

    @override
    def __set__(self, obj: T, value: dict[K, P] | None) -> None:
        obj.__dict__[self.attr_name] = value


def _substitute(annotation: object, type_mapping: Mapping[object, object]) -> object:
    """
    Replace the type variables in `annotation` with their types in `type_mapping`.

    Those in a union or generic alias too, such as T in `T | None`, which a class
    of its own, generic or not, keeps.
    """
    if isinstance(annotation, TypeVar):
        return type_mapping.get(annotation, annotation)
    parameters = cast("tuple[object, ...]", getattr(annotation, "__parameters__", ()))
    if isinstance(annotation, type) or not parameters:
        return annotation
    # A union or alias of type variables takes types for them in their order.
    generic = cast("Mapping[tuple[object, ...], object]", annotation)
    return generic[tuple(type_mapping.get(p, p) for p in parameters)]


class DataTypeMeta(type):
    __refs__: list[  # pyright: ignore[reportUninitializedInstanceVariable]
        Reference[type, Any] | ListReference[type, Any] | DictReference[type, Any, Any]
    ]
    __dates__: frozenset[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    """The properties whose type is Date, by the names the server gives them."""
    _parameterized_cache: dict[tuple[Any, ...], type]  # pyright: ignore[reportUninitializedInstanceVariable]

    class UNSET: ...

    def __new__(
        cls: type[type],
        name: str,
        bases: tuple[type, ...],
        dct: dict[str, Any],
        **kwargs: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
    ) -> type:
        # A subclass has the properties of its bases as well as its own, which
        # replace any of theirs of the same name.
        refs: dict[str, Any] = {}
        for base in reversed(bases):
            refs |= {ref.true_name: ref for ref in getattr(base, "__refs__", ())}  # pyright: ignore[reportAny]
        for key, val in dct.items():  # pyright: ignore[reportAny]
            _ = refs.pop(key, None)  # pyright: ignore[reportAny]
            if isinstance(val, (Reference, ListReference, DictReference)):
                refs[key] = val
        dct["__refs__"] = list(refs.values())
        new_cls = super().__new__(cls, name, bases, dct, **kwargs)  # pyright: ignore[reportCallIssue, reportUnknownVariableType]
        new_cls._parameterized_cache = {}
        # Now that each property has its name.
        new_cls.__dates__ = frozenset(
            ref.attr_name  # pyright: ignore[reportAny]
            for ref in refs.values()  # pyright: ignore[reportAny]
            if is_date(ref.__ref_type__)  # pyright: ignore[reportAny]
        )
        return new_cls  # pyright: ignore[reportUnknownVariableType]

    if not TYPE_CHECKING:

        def __getitem__(cls, type_args: Any) -> type:  # noqa: ANN401
            if not isinstance(type_args, tuple):
                type_args = (type_args,)

            if type_args in cls._parameterized_cache:
                return cls._parameterized_cache[type_args]

            name = f"{cls.__name__}[{','.join(getattr(t, '__name__', str(t)) for t in type_args)}]"  # noqa: E501
            new_cls = type.__new__(type(cls), name, (cls,), {"_is_parameterized": True})

            # 1. Extract the original TypeVars from the base class
            type_params: tuple[TypeVar, ...] = getattr(cls, "__type_params__", ())
            if not type_params and hasattr(cls, "__parameters__"):
                type_params = cls.__parameters__

            # 2. Create a mapping of TypeVar -> Resolved Type (e.g., {~T: AddedItem})
            type_mapping = dict(zip(type_params, type_args, strict=True))

            # 3. Rebuild the Pydantic model from scratch
            fields: dict[str, tuple[type, Any]] = {}
            for ref in cls.__refs__:
                # Map the TypeVars to the resolved types
                if isinstance(ref, DictReference):
                    key_type = _substitute(ref.__ref_type__[0], type_mapping)
                    val_type = _substitute(ref.__ref_type__[1], type_mapping)
                    type_cls = dict[key_type, val_type]

                elif isinstance(ref, ListReference):
                    base_type = _substitute(ref.__ref_type__, type_mapping)
                    type_cls = list[base_type]

                else:
                    type_cls = _substitute(ref.__ref_type__, type_mapping)

                f_args = ref.field_kwargs

                args = {
                    "default": None if ref.nullable else cls.UNSET(),
                    "alias": _to_camel(ref.attr_name),
                    **f_args,
                }

                fields[ref.attr_name] = (
                    type_cls if not ref.nullable else (type_cls | None),
                    Field(**args),
                )

            # Generate a strictly typed, non-generic model for this instantiation
            new_cls.__pydantic_model__ = create_model(
                name, **fields, __config__={"extra": "allow"}
            )

            cls._parameterized_cache[type_args] = new_cls
            return new_cls


class _DataType(metaclass=DataTypeMeta):
    __pydantic_model__: type[BaseModel]  # pyright: ignore[reportUninitializedInstanceVariable]

    @classmethod
    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401  # pyright: ignore[reportAny]
        super().__init_subclass__(**kwargs)
        # Skip generation if this class was dynamically parameterized via __getitem__,
        # or only refers to a call's result, as `then` makes: nothing validates into
        # one, and the model of all its properties would be built on every call.
        parameterized: bool = getattr(cls, "_is_parameterized", False)
        bound = "__call_id__" in vars(cls)
        if not (parameterized or bound):
            cls.__pydantic_init_subclass__(**kwargs)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401  # pyright: ignore[reportAny]
        fields: dict[str, tuple[Any, Any]] = {}

        for ref in cls.__refs__:
            if isinstance(ref, DictReference):
                type_cls = dict[ref.__ref_type__[0], ref.__ref_type__[1]]
            elif isinstance(ref, ListReference):
                type_cls = list[ref.__ref_type__]
            else:
                type_cls = ref.__ref_type__

            f_args = ref.field_kwargs
            if "default" in f_args:
                del f_args["default"]
            if "default_factory" in f_args:
                del f_args["default_factory"]

            args = {
                "default": None if ref.nullable else cls.UNSET(),
                "alias": _to_camel(ref.attr_name),
                **f_args,
            }

            fields[ref.attr_name] = (
                type_cls if not ref.nullable else (type_cls | None),
                Field(  # pyright: ignore[reportCallIssue]
                    **args  # pyright: ignore[reportArgumentType]
                ),
            )

        cls.__pydantic_model__ = create_model(
            f"{cls.__name__}Model",
            **fields,  # pyright: ignore[reportArgumentType, reportCallIssue]
            __config__={"extra": "allow"},
        )

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,  # noqa: ANN401  # pyright: ignore[reportAny]
        handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        # Determine if we are validating a generic alias
        origin = get_origin(source_type)  # pyright: ignore[reportAny]
        generic: type[BaseModel] | None = None
        if origin is not None and hasattr(origin, "__pydantic_model__"):  # pyright: ignore[reportAny]
            args = get_args(source_type)
            generic = origin.__pydantic_model__[args]  # pyright: ignore[reportAny]

        def validate_and_construct[T](value: T) -> T:
            if isinstance(value, cls):
                return value  # pyright: ignore[reportReturnType]

            # Read now, not when the schema is built: a type that holds itself, as
            # a body part holds its sub-parts, has its schema built while its own
            # model is, before there is one to read.
            pydantic_model = generic or cls.__pydantic_model__

            # Map raw dicts recursively into the resolved Pydantic model
            if isinstance(value, dict):
                validated_model = pydantic_model(**value)
            elif isinstance(value, pydantic_model):
                validated_model = value
            else:
                msg = f"Expected dict or {cls.__name__}, got {type(value)}"
                raise TypeError(msg)

            # Reconstruct the _DataType and bypass __init__
            obj = cls.__new__(cls)
            for field, field_value in validated_model:  # pyright: ignore[reportAny]
                obj.__dict__[field] = field_value  # pyright: ignore[reportIndexIssue]
            return obj  # pyright: ignore[reportReturnType]

        return core_schema.no_info_plain_validator_function(validate_and_construct)

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401  # pyright: ignore[reportAny]
        for ref in self.__class__.__refs__:
            if ref.true_name in kwargs:
                self.__dict__[ref.attr_name] = kwargs[ref.true_name]  # pyright: ignore[reportIndexIssue]
                continue
            # Auto-populate single-value Literal discriminators (e.g. "@type").
            ref_type = getattr(ref, "__ref_type__", None)
            if get_origin(ref_type) is Literal:
                literal_args = get_args(ref_type)
                if len(literal_args) == 1:
                    self.__dict__[ref.attr_name] = literal_args[0]  # pyright: ignore[reportIndexIssue]
                    continue
            self.__dict__[ref.attr_name] = DataTypeMeta.UNSET  # pyright: ignore[reportIndexIssue]

    @override
    def __repr__(self) -> str:
        all_props: list[str] = []
        for ref in self.__class__.__refs__:
            if isinstance(val := self.__dict__[ref.attr_name], DataTypeMeta.UNSET):  # pyright: ignore[reportAny]
                all_props.append(f"{ref.attr_name}=<Not Provided>")
            else:
                all_props.append(f"{ref.attr_name}={val!r}")
        return f"{self.__class__.__name__}({', '.join(all_props)})"

    def raise_on_error(self) -> Self:
        return self

    def is_error(self) -> Literal[False]:
        return False

    def value_of[P, D](
        self, reference: ReferenceBase[Any, P], default: D = None
    ) -> P | D:
        """
        Read a property the server may have left out, or `default` if it did.

        Reading such a property as an attribute raises TypeError instead.
        """
        try:
            return _read(self, reference.attr_name, DataTypeMeta.UNSET)  # pyright: ignore[reportAny]
        except TypeError:
            return default

    def to_dict(self) -> dict[str, Any]:
        dates = type(self).__dates__
        return {
            k: serialize_obj(v, date if k in dates else utc_date)
            for k, v in self.__dict__.items()  # pyright: ignore[reportAny]
            # Unset on an object made here, or left out by the server.
            if v is not DataTypeMeta.UNSET and not isinstance(v, DataTypeMeta.UNSET)
        }


@dataclass_transform(
    field_specifiers=(
        Reference,
        ListReference,
        NullReference,
        DictReference,
        NullListReference,
        NullDictReference,
    )
)
class DataType(_DataType): ...


ResponseType = _DataType
"""
The base of what methods respond with, such as GetResponse, and the objects in it
that aren't data types: a capability's own response types subclass it. Its fields
are plain class attributes, `total = NullReference[Self, int](int)`.
"""


class MethodResponse:
    @classmethod
    def __new_call_id__(cls) -> str:
        # Unique in a request, which its responses are told apart by (RFC 8620,
        # section 3.2): 48 random bits.
        return f"c_{uuid.uuid4().hex[:12]}"


class MethodCall(NamedTuple):
    method_name: str
    args: dict[str, Any]
    call_id: str
    resp_cls: type[Any]
    tag: str | None
    capability: str | None = None
    """
    The URI of the capability the method is of, when it isn't its data type's:
    Blob/get is the blob extension's (RFC 9404), though Blob is core's. The request
    names it in `using`, and the call's default account is its primary account.
    """
    refers_to: tuple[str, ...] = ()
    """
    The names of other data types the call is about, whose capabilities the
    request must name in `using` too, as Blob/lookup's typeNames.
    """


type AnyChain = MethodChain[*tuple[Any, ...]]
"""A chain of any calls."""


class MethodChain[*Ts]:
    """
    Method calls to send as one request, typed by the response of each in turn.

    `then` adds calls after these. Given a function, it calls it with the response
    type of the last call so far, whose properties refer to that call's result.
    """

    def __init__(self, calls: list[MethodCall]) -> None:
        self.calls: list[MethodCall] = calls

    # A type argument list can unpack only one TypeVarTuple, so the calls added
    # can't be one, and there is an overload for each number of them.
    @overload
    def then[*H, L, A](
        self: "MethodChain[*H, L]",
        cmd: "Callable[[type[L]], MethodChain[A]] | MethodChain[A]",
    ) -> "MethodChain[*H, L, A]": ...
    @overload
    def then[*H, L, A, B](
        self: "MethodChain[*H, L]",
        cmd: "Callable[[type[L]], MethodChain[A, B]] | MethodChain[A, B]",
    ) -> "MethodChain[*H, L, A, B]": ...
    @overload
    def then[*H, L, A, B, C](
        self: "MethodChain[*H, L]",
        cmd: "Callable[[type[L]], MethodChain[A, B, C]] | MethodChain[A, B, C]",
    ) -> "MethodChain[*H, L, A, B, C]": ...
    @overload
    def then(self, cmd: "Callable[[Any], AnyChain] | AnyChain") -> "AnyChain": ...
    def then(self, cmd: "Callable[[Any], AnyChain] | AnyChain") -> "AnyChain":
        if callable(cmd):
            # Extract metadata from the immediately preceding call
            last_call = self.calls[-1]

            # Dynamically subclass to pass context to the descriptors
            class BoundResponse(last_call.resp_cls):  # pyright: ignore[reportAny]
                __call_id__: str = last_call.call_id
                __method_name__: str = last_call.method_name
                __path_prefix__: str = ""

            next_chain = cmd(BoundResponse)
            return MethodChain(self.calls + next_chain.calls)
        return MethodChain(self.calls + cmd.calls)

    def tag(self, label: str) -> Self:
        last_call = self.calls[-1]._asdict()
        last_call["tag"] = label
        self.calls[-1] = MethodCall(**last_call)
        return self

    def _with_args(self, args: Mapping[str, Any]) -> Self:
        """
        Add arguments to the last call, such as those of a capability's own method.

        Name them as JMAP does ("fetchHTMLBodyValues"). A None is left out, and a
        reference to an earlier result goes as one ("#name").
        """
        extra: dict[str, Any] = {}
        for name, value in args.items():  # pyright: ignore[reportAny]
            extra |= bind_arg(name, value)
        last_call = self.calls[-1]
        self.calls[-1] = last_call._replace(args={**last_call.args, **extra})
        return self

    def _returning[R](self: "MethodChain[Any]", resp_cls: type[R]) -> "MethodChain[R]":
        """Type this one call's response as `resp_cls`, such as one with more in it."""
        [call] = self.calls
        return MethodChain[R]([call._replace(resp_cls=resp_cls)])
