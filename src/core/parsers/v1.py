import re
from typing import Iterator
import logging

from .base import BaseParser
from .base import ParserException
from core.models import BatchCommand


logger = logging.getLogger(__name__)


class V1CommandParser(BaseParser):
    CREATE_PROPERTY_ALLOWED_DATATYPES = [
        "commonsMedia",
        "globe-coordinate",
        "wikibase-item",
        "wikibase-property",
        "string",
        "monolingualtext",
        "external-id",
        "quantity",
        "time",
        "url",
        "math",
        "geo-shape",
        "musical-notation",
        "tabular-data",
        "wikibase-lexeme",
        "wikibase-form",
        "wikibase-sense",
    ]
    WHAT = {"L": "label", "D": "description", "A": "alias", "S": "sitelink"}

    def parse_triplet_or_statement_id(self, elements):
        # TODO: this should be the new default for all operations
        # gradually implementing it
        llen = len(elements)
        if llen == 1 and '$' in elements[0]:
            statement_id = elements[0]
            entity_id = statement_id.split("$")[0]
            if self.get_entity_type(entity_id) is None:
                raise ParserException(f"Invalid entity {entity_id}")
            return {"statement_id": statement_id, "entity": {"id": entity_id}}
        elif llen == 1 and '-' in elements[0]:
            statement_id = elements[0]
            entity_id = statement_id.split("-")[0]
            if self.get_entity_type(entity_id) is None:
                raise ParserException(f"Invalid entity {entity_id}")
            statement_id = statement_id.replace("-", "$", 1)
            return {"statement_id": statement_id, "entity": {"id": entity_id}}
        elif llen == 3:
            entity_id = elements[0]
            entity_type = self.get_entity_type(entity_id)
            if entity_type is None:
                raise ParserException(f"Invalid entity {entity_id}")
            property_id = elements[1]
            if not self.is_valid_property_id(property_id):
                raise ParserException(f"Invalid property '{property_id}'")
            value = self.parse_value(elements[2])
            if value is None:
                raise ParserException(f"Invalid value {elements[2]}")
            return {
                "entity": {"type": entity_type, "id": entity_id},
                "property": property_id,
                "value": value,
            }
        else:
            raise ParserException("Statement is QID|PID|Value or QID-StatementId")

    def parse_placeholder_definition(self, value):
        value = value.strip()
        if not self.is_placeholder(value):
            raise ParserException(
                f"Invalid placeholder '{value}': use letters, digits, '_' or '-' "
                "inside curly braces, like {Person_A}"
            )
        return value

    def parse_create(self, elements):
        llen = len(elements)
        if llen > 2:
            raise ParserException("CREATE command can have at most 2 columns")
        # TODO: maybe change this 'type' to 'what', to be like the others
        data = {"action": "create", "type": "item"}
        if llen == 2:
            data["placeholder"] = self.parse_placeholder_definition(elements[1])
        return data

    def parse_create_property(self, elements):
        llen = len(elements)
        if llen not in (2, 3):
            raise ParserException("CREATE PROPERTY command must have 2 or 3 columns")
        else:
            datatype = elements[1]
            if datatype not in self.CREATE_PROPERTY_ALLOWED_DATATYPES:
                raise ParserException(
                    f"CREATE PROPERTY datatype allowed values: {self.CREATE_PROPERTY_ALLOWED_DATATYPES}"
                )
            data = {"action": "create", "type": "property", "data": datatype}
            if llen == 3:
                data["placeholder"] = self.parse_placeholder_definition(elements[2])
            return data

    def parse_merge(self, elements):
        llen = len(elements)
        if llen != 3:
            raise ParserException("MERGE command must have 3 columns")
        else:
            item1 = elements[1].strip()
            item2 = elements[2].strip()
            try:
                item1_id = int(item1[1:])
                item2_id = int(item2[1:])
                if item1_id > item2_id:
                    # Always merge into older item
                    item1, item2 = item2, item1
                return {
                    "action": "merge",
                    "type": "item",
                    "item1": item1,
                    "item2": item2,
                }
            except ValueError:
                raise ParserException(
                    f"MERGE items wrong format item1=[{item1}] item2=[{item2}]"
                )

    def parse_remove_qualifier(self, elements):
        # We are blocking with 6 columns, but, in the future,
        # we may accept removing multiple qualifiers if we want to
        # same for references
        llen = len(elements)
        if llen != 6:
            raise ParserException("REMOVE_QUAL command must be Qid|Pid|value|Pid|value")
        elements.pop(0)
        data = self.parse_statement(elements, elements[0].upper())
        data["action"] = "remove"
        data["what"] = "qualifier"
        if len(data.get("qualifiers", [])) != 1:
            raise ParserException("REMOVE_QUAL command must have 1 qualifier")
        if len(data.get("references", [])) != 0:
            raise ParserException("REMOVE_QUAL command must have no references")
        return data

    def parse_remove_reference(self, elements):
        oprt = str(elements[0])
        is_block = oprt == "REMOVE_REF_BLOCK"
        llen = len(elements)
        if llen != 6:
            raise ParserException(f"{oprt} command must be Qid|Pid|value|Sid|value")
        elements.pop(0)
        data = self.parse_statement(elements, elements[0].upper())
        data["action"] = "remove"
        data["what"] = "reference_block" if is_block else "reference"
        if len(data.get("references", [])) != 1:
            raise ParserException(f"{oprt} command must have 1 reference")
        if len(data.get("qualifiers", [])) != 0:
            raise ParserException(f"{oprt} command must have no qualifiers")
        return data

    def parse_statement_by_id(self, elements):
        llen = len(elements)
        if llen != 2:
            raise ParserException("remove statement by ID command must have 2 columns")
        else:
            _id = elements[1].strip()
            _split = _id.split("$")
            if self.is_placeholder(_split[0]):
                raise ParserException("Placeholders can not be used in statement ids")
            if len(_split) != 2:
                raise ParserException(
                    "ITEM ID format in REMOVE STATEMENT must be Q1234$UUID"
                )
            return {
                "action": "remove",
                "what": "statement",
                "statement_id": _id,
                "entity": {"id": _split[0]},
            }

    def parse_switch_value(self, elements):
        llen = len(elements)
        if llen != 5:
            raise ParserException("SWITCH_VALUE command must be QID|PID|old_value|new_value")
        elements.pop(0)

        # since value is only parsed inside `parse_statement`,
        # we do this workaround to get it
        new = list(elements)
        new.pop(2)
        value_switch = self.parse_statement(new, new[0].upper())["value"]

        elements.pop(3)
        data = self.parse_statement(elements, elements[0].upper())
        data["action"] = "switch"
        data["what"] = "value"
        data["value_switch"] = value_switch
        data["operation"] = BatchCommand.Operation.SWITCH_STATEMENT_VALUE
        return data

    def parse_switch_property(self, elements):
        llen = len(elements)
        if llen != 5 and llen != 3:
            raise ParserException("SWITCH_PROPERTY command must be QID|PID|value|new_PID")
        elements.pop(0)

        property_switch = elements.pop(-1)
        if not self.is_valid_property_id(property_switch):
            raise ParserException(f"Invalid property '{property_switch}'")

        data = self.parse_triplet_or_statement_id(elements)
        data["action"] = "switch"
        data["what"] = "property"
        data["property_switch"] = property_switch
        data["operation"] = BatchCommand.Operation.SWITCH_STATEMENT_PROPERTY
        return data

    def parse_switch_property_and_value(self, elements):
        llen = len(elements)
        if llen != 6:
            raise ParserException("SWITCH_PROPERTY_AND_VALUE command must be QID|PID|value|new_PID|new_value")
        elements.pop(0)

        # qid|pid|value|new_pid|new_value
        property_switch = elements.pop(3)
        if not self.is_valid_property_id(property_switch):
            raise ParserException(f"Invalid property '{property_switch}'")

        # since value is only parsed inside `parse_statement`,
        # we do this workaround to get it
        # qid|pid|value|new_value
        new = list(elements)
        new.pop(2)
        value_switch = self.parse_statement(new, new[0].upper())["value"]

        # qid|pid|value
        elements.pop(3)
        data = self.parse_statement(elements, elements[0].upper())
        data["action"] = "switch"
        data["what"] = "property"
        data["property_switch"] = property_switch
        data["value_switch"] = value_switch
        data["operation"] = BatchCommand.Operation.SWITCH_STATEMENT_PROPERTY_AND_VALUE
        return data

    def parse_statement(self, elements, first_command):
        llen = len(elements)
        if llen < 3:
            raise ParserException(
                "Statement must contain at least entity, property and value"
            )

        if first_command[0] == "-":
            action = "remove"
            entity = first_command[1:].strip()
        elif first_command[0] == "+":
            action = "create"
            entity = first_command[1:].strip()
        else:
            action = "add"
            entity = first_command

        # Placeholders are case-sensitive, so undo the uppercasing
        # done to the first column
        original_entity = elements[0].strip()
        if original_entity[:1] in ("-", "+"):
            original_entity = original_entity[1:].strip()
        if self.is_placeholder(original_entity):
            entity = original_entity

        entity_type = self.get_entity_type(entity)
        logger.debug(f"{entity} is of type {entity_type}")
        if entity_type is None:
            raise ParserException(f"Invalid entity {entity}")

        vvalue = self.parse_value(elements[2])

        if vvalue is None:
            raise ParserException(f"Invalid value {elements[2]}")

        if llen >= 3 and elements[1][0] == "A":
            aliases = []
            lang = elements[1][1:]
            for el in elements[2:]:
                valias = self.parse_value(el.strip())
                if not valias or valias["type"] != "string":
                    raise ParserException("alias must be a string instance")
                aliases.append(valias["value"])
            data = {
                "action": action,
                "what": "alias",
                "language": lang,
                "item": entity,
                "value": {"type": "aliases", "value": aliases},
            }

        elif llen == 3 and elements[1][0] in ["L", "D", "S"]:
            # We are adding / removing a LABEL, ALIAS, DESCRIPTION or SITELINK to our property
            what = self.WHAT[elements[1][0]]
            if not vvalue or vvalue["type"] != "string":
                raise ParserException(f"{what} must be a string instance")

            lang = elements[1][1:]
            data = {"action": action, "what": what, "item": entity, "value": vvalue}
            # remove if it's empty string
            if vvalue["value"] == "":
                data["action"] = "remove"

            if what == "sitelink":
                data["site"] = lang
            else:
                data["language"] = lang

        else:
            # We are adding / removing values
            pproperty = elements[1]
            if not self.is_valid_property_id(pproperty):
                raise ParserException(f"Invalid property '{pproperty}'")

            data = {
                "action": action,
                "what": "statement",
                "entity": {"type": entity_type, "id": entity},
                "property": pproperty,
                "value": vvalue,
            }

            current_reference_block = []  # We can have multiple reference blocks
            references = [current_reference_block]
            has_references = False

            qualifiers = []

            if len(elements) >= 4 and self.is_valid_statement_rank(elements[3]):
                rank = elements.pop(3).strip()
                data["rank"] = {
                    "R-": "deprecated",
                    "R0": "normal",
                    "R+": "preferred",
                    "Rdeprecated": "deprecated",
                    "Rnormal": "normal",
                    "Rpreferred": "preferred",
                }[rank]

            # ITERATE OVER qualifiers or previous_references (key, value) pairs
            index = 3
            while index + 1 < llen:
                key = elements[index].strip()
                value = self.parse_value(elements[index + 1].strip())

                if value is None:
                    raise ParserException(
                        f"Invalid value {elements[index + 1].strip()}"
                    )

                if key[0] == "P":  # PROPERTIES
                    if not self.is_valid_property_id(key):
                        raise ParserException(f"Invalid qualifier property {key}")
                    qualifiers.append({"property": key, "value": value})

                else:  # REFERENCES
                    if key.startswith("!S"):
                        # !S marks the beggining of a new reference block
                        current_reference_block = []
                        references.append(current_reference_block)
                        key = key[1:]

                    if not self.is_valid_source_id(key):
                        raise ParserException(f"Invalid source {key}")

                    current_reference_block.append(
                        {"property": "P" + key[1:], "value": value}
                    )
                    has_references = True

                index += 2

            if has_references:
                data["references"] = references

            if qualifiers:
                data["qualifiers"] = qualifiers

        return data

    def parse_comment(self, raw_command):
        comment = None
        m = re.search(r"^(.*?)\s*\/\*\s*(.*?)\s*\*\/\s*$", raw_command)
        if m:  # Extract comment as summary
            comment = m.group(2)
            raw_command = m.group(1)
        return raw_command, comment

    def parse_command(self, raw_command):
        raw_command, comment = self.parse_comment(raw_command)
        elements = raw_command.split("\t")
        if len(elements) == 0:
            raise ParserException("Empty command statement")
        elements = [el.strip() for el in elements if len(el.strip()) > 0]

        first_command = elements[0].upper().strip()

        if first_command == "CREATE":
            logger.debug(f"parsing create: {elements}")
            data = self.parse_create(elements)
        elif first_command == "CREATE_PROPERTY":
            logger.debug(f"parsing create property: {elements}")
            data = self.parse_create_property(elements)
        elif first_command == "MERGE":
            logger.debug(f"parsing merge: {elements}")
            data = self.parse_merge(elements)
        elif first_command == "-STATEMENT":
            logger.debug(f"parsing statement by id: {elements}")
            data = self.parse_statement_by_id(elements)
        elif first_command == "REMOVE_QUAL":
            logger.debug(f"parsing remove qualifier: {elements}")
            data = self.parse_remove_qualifier(elements)
        elif first_command in ("REMOVE_REF", "REMOVE_REF_BLOCK"):
            logger.debug(f"parsing remove reference: {elements}")
            data = self.parse_remove_reference(elements)
        elif first_command == "SWITCH_VALUE":
            logger.debug(f"parsing switch value: {elements}")
            data = self.parse_switch_value(elements)
        elif first_command == "SWITCH_PROPERTY":
            logger.debug(f"parsing switch property: {elements}")
            data = self.parse_switch_property(elements)
        elif first_command == "SWITCH_PROPERTY_AND_VALUE":
            logger.debug(f"parsing switch property and value: {elements}")
            data = self.parse_switch_property_and_value(elements)
        else:
            logger.debug(f"parsing statement: {elements}/{first_command}")
            data = self.parse_statement(elements, first_command)

        if comment:
            data["summary"] = comment

        return data

    def parse(self, raw_commands) -> Iterator[BatchCommand]:
        # Use placeholders to temporarily replace quoted content
        placeholder = "___QSTS3_PLACEHOLDER___"

        # Regex to match quoted strings and comments/summaries
        quoted_pattern = r'("("")?)(?:\\.|[^\\])*?\1|\/\*.*?\*\/'
        placeholders = []

        def replace_with_placeholder(match):
            placeholders.append(match.group(0))
            return placeholder

        raw_commands = re.sub(
            quoted_pattern,
            replace_with_placeholder,
            raw_commands,
            flags=re.DOTALL
        )

        def restore_placeholders(command):
            while placeholder in command:
                command = command.replace(placeholder, placeholders.pop(0), 1)
            return command

        commands = raw_commands.replace("||", "\n").replace("|", "\t")
        commands = [restore_placeholders(c.strip()) for c in commands.split("\n") if c.strip()]

        defined_placeholders = {}

        for index, raw_command in enumerate(commands):
            bc = BatchCommand(
                index=index,
                raw=raw_command,
                json={},
                action=BatchCommand.ACTION_CREATE,
                status=BatchCommand.STATUS_INITIAL,
            )
            try:
                command = self.parse_command(raw_command)
                if command["action"] == "force_add" and command["what"] == "statement":
                    bc.action = BatchCommand.ACTION_ADD
                if command["action"] == "add":
                    bc.action = BatchCommand.ACTION_ADD
                    what = command.get("what")
                    if what == "sitelink":
                        bc.operation = bc.Operation.SET_SITELINK
                    elif what == "label":
                        bc.operation = bc.Operation.SET_LABEL
                    elif what == "description":
                        bc.operation = bc.Operation.SET_DESCRIPTION
                    elif what == "alias":
                        bc.operation = bc.Operation.ADD_ALIAS
                    elif what == "statement":
                        bc.operation = bc.Operation.SET_STATEMENT
                elif command["action"] == "remove":
                    bc.action = BatchCommand.ACTION_REMOVE
                    what = command.get("what")
                    if what == "statement":
                        if "statement_id" in command:
                            bc.operation = bc.Operation.REMOVE_STATEMENT_BY_ID
                        else:
                            bc.operation = bc.Operation.REMOVE_STATEMENT_BY_VALUE
                    elif what == "sitelink":
                        bc.operation = bc.Operation.REMOVE_SITELINK
                    elif what == "label":
                        bc.operation = bc.Operation.REMOVE_LABEL
                    elif what == "description":
                        bc.operation = bc.Operation.REMOVE_DESCRIPTION
                    elif what == "alias":
                        bc.operation = bc.Operation.REMOVE_ALIAS
                    elif what == "qualifier":
                        bc.operation = bc.Operation.REMOVE_QUALIFIER
                    elif what == "reference":
                        bc.operation = bc.Operation.REMOVE_REFERENCE
                    elif what == "reference_block":
                        bc.operation = bc.Operation.REMOVE_REFERENCE_BLOCK
                elif command["action"] == "create":
                    bc.action = BatchCommand.ACTION_CREATE
                    what_or_type = command.get("type", command.get("what"))
                    if what_or_type == "item":
                        bc.operation = bc.Operation.CREATE_ITEM
                    elif what_or_type == "property":
                        bc.operation = bc.Operation.CREATE_PROPERTY
                    elif what_or_type == "statement":
                        bc.operation = bc.Operation.CREATE_STATEMENT
                elif command["action"] == "merge":
                    bc.action = BatchCommand.ACTION_MERGE
                elif command.get("operation"):
                    bc.operation = command["operation"] # TODO: this could be done for all operations here
                bc.user_summary = command.pop("summary", None)
                bc.json = command
                self.check_placeholders(bc, defined_placeholders)
            except ParserException as e:
                bc.status = BatchCommand.STATUS_ERROR
                bc.message = e.message

            yield bc
