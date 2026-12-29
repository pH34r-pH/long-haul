"""Host-owned Python loops for an admitted list-of-lists helper."""

import ast
import keyword
import textwrap
from dataclasses import dataclass


def _signature(text):
    try:
        tree = ast.parse(f"def {text}:\n    pass")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid scaffold signature") from exc
    fn = tree.body[0]
    args = fn.args
    if (
        len(tree.body) != 1
        or len(fn.body) != 1
        or not isinstance(fn.body[0], ast.Pass)
        or args.vararg
        or args.kwarg
        or args.defaults
        or args.kwonlyargs
        or args.posonlyargs
        or getattr(fn, "type_params", ())
    ):
        raise ValueError("scaffolds require fixed positional arguments")
    return fn


def _element(node, container):
    if not (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == container
    ):
        raise ValueError(f"grouped scaffold requires {container} annotation")
    return node.slice


def _width(helper, target):
    item = _element(_element(helper.returns, "list"), "list")
    result = _element(target.returns, "list")
    if ast.dump(item) == ast.dump(result):
        return 1
    fields = _element(result, "tuple")
    if (
        not isinstance(fields, ast.Tuple)
        or len(fields.elts) not in (3, 5, 7, 9)
        or not isinstance(fields.elts[0], ast.Name)
        or fields.elts[0].id != "int"
        or any(ast.dump(t) != ast.dump(item) for t in fields.elts[1:])
    ):
        raise ValueError("expected a group number and 2, 4, 6 or 8 items")
    return len(fields.elts) - 1


@dataclass(frozen=True)
class Grouped:
    target: str
    helper: str
    arguments: tuple[str, ...]
    module: str | None
    width: int

    @classmethod
    def for_task(cls, project, key):
        source = project.design.tasks[key].operation.source
        slots = project.slots
        return cls.bind(
            project.clarifications[key].signature,
            project.clarifications[source].signature,
            slots[source].path,
            slots[key].path,
        )

    @classmethod
    def bind(cls, signature, source, source_path, target_path):
        from .local_design import _module

        target, helper = _signature(signature), _signature(source)
        names = tuple(arg.arg for arg in target.args.args)
        if ast.dump(target.args) != ast.dump(helper.args):
            raise ValueError("source and target must take identical arguments")
        if helper.name in (*names, target.name) or any(
            name.startswith("_lh_") for name in (*names, helper.name, target.name)
        ):
            raise ValueError("scaffold name collision")
        module = None if source_path == target_path else _module(source_path)
        if module and any(keyword.iskeyword(part) for part in module.split(".")):
            raise ValueError("invalid scaffold import")
        return cls(target.name, helper.name, names, module, _width(helper, target))

    def choices(self):
        if self.width == 1:
            return {"traversal": ["by_group", "by_depth"]}
        positions = [
            f"{side}_{i}"
            for side in ("left", "right")
            for i in range(1, self.width // 2 + 1)
        ]
        return {
            "layout": ["consecutive", "outside_in"],
            "label": ["zero_based", "one_based"],
            **{f"field_{i}": positions for i in range(1, self.width + 1)},
        }

    def schema(self):
        choices = self.choices()
        return {
            "type": "object",
            "properties": {
                k: {"type": "string", "enum": options} for k, options in choices.items()
            },
            "required": list(choices),
            "additionalProperties": False,
        }

    def instructions(self):
        prefix = f"The host calls {self.helper} once with the original arguments. "
        if self.width == 1:
            return prefix + (
                "Choose traversal: by_group emits each complete group in turn. "
                "by_depth visits each group at each depth, skipping exhausted groups. "
                "Every item is emitted unchanged."
            )
        return prefix + (
            f"Each group is a multiple of {self.width} items. Choose layout: consecutive takes "
            f"successive blocks of {self.width}. outside_in takes {self.width // 2} items from "
            "each end then moves inward. Choose label for the group number (zero_based or "
            "one_based), constant across its blocks. The first tuple value is that label. "
            f"Choose field_1 through field_{self.width} in output order for the remaining values. "
            "left_1 is the first item of the current block, right_1 the last. "
            "Higher numbers count inward from that end."
        )

    def body(self, answer):
        choices = self.choices()
        if (
            type(answer) is not dict
            or answer.keys() != choices.keys()
            or any(type(v) is not str or v not in choices[k] for k, v in answer.items())
        ):
            raise ValueError("invalid grouped scaffold choices")
        lines = ["import builtins as _lh_b"]
        if self.module:
            lines.append(f"from {self.module} import {self.helper}")
        lines.extend(
            [
                f"_lh_groups = {self.helper}({', '.join(self.arguments)})",
                "_lh_output = []",
            ]
        )
        if self.width > 1:
            lines.extend(self._blocks(answer))
        elif answer["traversal"] == "by_group":
            lines.extend(
                ["for _lh_group in _lh_groups:", "    _lh_output.extend(_lh_group)"]
            )
        else:
            lines.extend(
                [
                    "_lh_depths = _lh_b.max((_lh_b.len(g) for g in _lh_groups), default=0)",
                    "for _lh_depth in _lh_b.range(_lh_depths):",
                    "    for _lh_group in _lh_groups:",
                    "        if _lh_depth < _lh_b.len(_lh_group):",
                    "            _lh_output.append(_lh_group[_lh_depth])",
                ]
            )
        return "\n".join([*lines, "return _lh_output"])

    def _blocks(self, answer):
        width = self.width
        start = int(answer["label"] == "one_based")
        positions = {}
        for i in range(width // 2):
            positions[f"left_{i + 1}"] = f"_lh_group[_lh_left + {i}]"
            positions[f"right_{i + 1}"] = f"_lh_group[_lh_right - {i}]"
        fields = ", ".join(positions[answer[f"field_{i}"]] for i in range(1, width + 1))
        nested = answer["layout"] == "outside_in"
        right = "_lh_size - 1 - _lh_left" if nested else f"_lh_left + {width - 1}"
        return [
            f"for _lh_number, _lh_group in _lh_b.enumerate(_lh_groups, {start}):",
            "    _lh_size = _lh_b.len(_lh_group)",
            f"    if _lh_size % {width}:",
            "        raise ValueError('incomplete group block')",
            f"    for _lh_depth in _lh_b.range(_lh_size // {width}):",
            f"        _lh_left = _lh_depth * {width // 2 if nested else width}",
            f"        _lh_right = {right}",
            f"        _lh_output.append((_lh_number, {fields}))",
        ]

    def function(self, answer):
        return f"def {self.target}({', '.join(self.arguments)}):\n" + textwrap.indent(
            self.body(answer), "    "
        )
