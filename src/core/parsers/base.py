import re

from decimal import Decimal
from django.utils.timezone import localdate

from core.placeholders import is_placeholder


class ParserException(Exception):
    def __init__(self, message):
        super(ParserException, self).__init__(message)
        self.message = message


class BaseParser(object):
    """
    Base parser. Can parse basic data ids for wikidata
    """

    def is_placeholder(self, value):
        return is_placeholder(value)

    def check_placeholders(self, command, defined: dict):
        """
        Validates the placeholders of a parsed BatchCommand against
        the placeholders defined by previous commands (name -> index).

        Placeholders must be defined by a CREATE command before they are used.
        Registers the placeholder if the command defines one.

        Raises ParserException on errors.
        """
        for name in command.placeholders_used():
            if name not in defined:
                raise ParserException(
                    f"Placeholder {name} is used before it is defined by a CREATE command"
                )
        name = command.placeholder
        if name is not None:
            if name in defined:
                raise ParserException(
                    f"Placeholder {name} is already defined by command #{defined[name]}"
                )
            defined[name] = command.index

    def is_valid_property_id(self, value):
        """
        Returns True if value is a valid PROPERTY ID
        PXXXX
        """
        return value is not None and re.match("^P\\d+$", value) is not None

    def is_valid_source_id(self, value):
        """
        Returns True if value is a valid SOURCE ID
        SXXXX
        """
        return value is not None and re.match("^S\\d+$", value) is not None

    def is_valid_lexeme_id(self, value):
        """
        Returns True if value is a valid LEXEME ID
        LXXXX
        """
        return value is not None and re.match("^L\\d+$", value) is not None

    def is_valid_form_id(self, value):
        """
        Returns True if value is a valid FORM ID
        LXXXX-FXXXX
        """
        return value is not None and re.match("^L\\d+\\-F\\d+", value) is not None

    def is_valid_sense_id(self, value):
        """
        Returns True if value is a valid SENSE ID
        LXXXX-SXXXX
        """
        return value is not None and re.match("^L\\d+\\-S\\d+", value) is not None

    def is_valid_item_id(self, value):
        """
        Returns True if value is a valid ITEM ID
        QXXXXX
        MXXXXX
        """
        return value is not None and (
            re.match("^Q\\d+$", value) is not None
            or re.match("^M\\d+$", value) is not None
        )

    def is_valid_entity_id(self, value):
        """
        Returns True if value is a valid entity id

        Item: Q1234
        Commons: M1234
        Properties: P1234
        Lexemes: L1234
        Forms: L1234-F1234
        Senses: L1234-S1234

        """
        return value is not None and (
            re.match(r"^[QMPL]\d+$", value) is not None
            or re.match(r"^L\d+\-[FS]\d+$", value) is not None
        )

    def is_valid_label(self, value):
        """
        Returns True if value is a valid label
        Len
        Lpt
        """
        return value is not None and re.match(r"^L[a-z-]{2,}$", value) is not None

    def is_valid_alias(self, value):
        """
        Returns True if value is a valid alias
        Aen
        Apt
        """
        return value is not None and re.match(r"^A[a-z-]{2,}$", value) is not None

    def is_valid_description(self, value):
        """
        Returns True if value is a valid description
        Den
        Dpt
        """
        return value is not None and re.match(r"^D[a-z-]{2,}$", value) is not None

    def is_valid_sitelink(self, value):
        """
        Returns True if value is a valid sitelink
        Swiki
        """
        return value is not None and re.match(r"^S[a-z]{2,}$", value) is not None

    def is_valid_statement_rank(self, value):
        """
        Returns True if value is a valid statemen rank
        Rdeprecated,  Rnormal,  Rpreferred
        R=, R0, R+
        """
        return (
            value is not None
            and re.match(r"^R(-|0|\+|deprecated|normal|preferred)$", value) is not None
        )

    def get_entity_type(self, entity):
        """
        Detects the entity type based on the pattern.
        Returns item, property, lexeme, form, sense if its a valid pattern.
        Returns None otherwise
        """
        if entity is not None:
            if entity == "LAST" or self.is_valid_item_id(entity):
                return "item"
            if self.is_placeholder(entity):
                return "item"
            if self.is_valid_property_id(entity):
                return "property"
            if self.is_valid_lexeme_id(entity):
                return "lexeme"
            if self.is_valid_form_id(entity):
                return "form"
            if self.is_valid_sense_id(entity):
                return "sense"
            if self.is_valid_alias(entity):
                return "alias"
            if self.is_valid_description(entity):
                return "description"
            if self.is_valid_label(entity):
                return "label"
            if self.is_valid_sitelink(entity):
                return "sitelink"
        return None

    def convert_to_utf8(self, s):
        if isinstance(s, str):
            return s.encode("utf-8").decode("utf-8")
        return s

    def parse_value_somevalue_novalue(self, v):
        """
        Returns somevalue data if v matches somevalue or novalue
        Returns None otherwise
        """
        if v in ["somevalue", "novalue"]:
            return {"value": v, "type": v}
        return None

    def parse_value_entity(self, v):
        """
        Returns ITEM data if v matches a valid entity id,
        being an item, a property, a lexeme, a form or a sense.

        Item: Q1234
        Commons: M1234
        Properties: P1234
        Lexemes: L1234
        Forms: L1234-F1234
        Senses: L1234-S1234

        Returns None otherwise
        """
        if v == "LAST":
            return {"type": "wikibase-entityid", "value": "LAST"}
        if self.is_placeholder(v):
            return {"type": "wikibase-entityid", "value": v}
        if self.is_valid_entity_id(v):
            return {"type": "wikibase-entityid", "value": v.upper()}
        return None

    def parse_value_string(self, v):
        """
        Returns string data if v matches a text value, that must be in double quotes:

        "Some text"
        "Algum texto"

        Returns None otherwise
        """
        string_match = re.match(r'^"(.*)"$', v)
        if string_match:
            return {
                "type": "string",
                "value": self.convert_to_utf8(string_match.group(1)).strip(),
            }
        return None

    def parse_value_monolingualtext(self, v):
        """
        Returns monolingualtext data if v matches a monolingual text value:

        en:"Some text"
        pt:"Algum texto"

        Returns None otherwise
        """
        monolingualtext_match = re.match(r'^([a-z_-]+):"(.*)"$', v)
        if monolingualtext_match:
            return {
                "type": "monolingualtext",
                "value": {
                    "language": monolingualtext_match.group(1),
                    "text": self.convert_to_utf8(
                        monolingualtext_match.group(2)
                    ).strip(),
                },
            }
        return None

    def parse_value_url(self, v):
        """
        Returns url data if v matches a monolingual text value:

        \"\"\"https://www.google.com\"\"\"
        \"\"\"http://www.google.com\"\"\"

        Returns None otherwise
        """
        url_match = re.match(r'^"""(http(s)?:.*)"""$', v)
        if url_match:
            return {
                # TODO: maybe implement again data_type: url
                "type": "string",
                "value": url_match.group(1),
            }
        return None

    def parse_value_commons_media_file(self, v):
        """
        Returns commons media data if v matches a monolingual text value:

        \"\"\"Some tex.jpg\"\"\"

        Returns None otherwise
        """
        url_match = re.match(r'^"""(.*\.(?:jpg|JPG|jpeg|JPEG|png|PNG))"""$', v)
        if url_match:
            return {
                # TODO: maybe implement again data_type: commonsMedia
                "type": "string",
                "value": url_match.group(1),
            }
        return None

    def parse_value_external_id(self, v):
        """
        Returns external-id data if v matches a monolingual text value:

        \"\"\"myid\"\"\"

        Returns None otherwise
        """
        id_match = re.match(r'^"""(.*)"""$', v)
        if id_match:
            return {
                # TODO: maybe implement again data_type: commonsMedia
                "type": "string",
                "value": id_match.group(1),
            }
        return None

    def parse_value_time(self, v):
        """
        Parses a Wikidata-style time value string with optional precision and calendar model.

        Examples:
        +1967-01-17T00:00:00Z/11           → Gregorian
        +1967-01-17T00:00:00Z/11/J         → Julian (Q1985786)
        +2968-09-22T00:00:00Z/11/C999999   → Custom calendar (Q999999)
        today or +today                    → Current date (Gregorian, precision 11)
        """

        if v.lower() in ['today', '+today']:
            today = localdate()
            # switch to +today-T00:00:00Z/11
            v = today.strftime('+%Y-%m-%dT00:00:00Z/11')

        pattern = re.compile(
            r"""^
            (?P<sign>[+-]?)                          # Optional sign
            (?P<year>\d+)-(?P<month>\d{2})-(?P<day>\d{2})
            T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})Z
            (?:/(?P<precision>\d+))?                 # Optional precision
            (?:
            /(?P<calendar>
            J |                             # Julian
            C(?P<custom_qid>\d+)           # Custom calendar
            )
            )?$
            """,
            re.VERBOSE,
        )

        match = pattern.match(v)
        if not match:
            return None

        precision = int(match.group("precision")) if match.group("precision") else 9
        calendar_code = match.group("calendar")
        custom_qid = match.group("custom_qid")

        if calendar_code == "J":
            calendar_model = "http://www.wikidata.org/entity/Q1985786"  # Julian
            v = v.replace("/J", "")
        elif calendar_code and custom_qid:
            calendar_model = f"http://www.wikidata.org/entity/Q{custom_qid}"  # Custom
            v = v.replace(f"/C{custom_qid}", "")
        else:
            calendar_model = "http://www.wikidata.org/entity/Q1985727"  # Gregorian

        if not match.group("sign"):
            v = "+" + v

        # Remove trailing precision if present (e.g. /11)
        v_clean = re.sub(r"/\d+$", "", v)

        return {
            "type": "time",
            "value": {
                "time": v_clean,
                "precision": precision,
                "calendarmodel": calendar_model,
            },
        }

    def parse_value_location(self, v):
        """
        Parses a geolocation value string, optionally with a custom globe.

        Examples:
            @43.26193/10.92708              - Default globe (Earth, Q2)
            @43.26193/10.92708/-3          - Default globe with a precision of 0.001 degree
            @43.26193/10.92708/arcmin      - Default globe with a precision of 1 arcminute
            @43.26193/10.92708/G123456     - Custom globe (Q123456)
            @43.26193/10.92708/G123456/-5  - Custom globe (Q123456) and custom precision of -5

            PRECISION:
            arcsec     to an arcsecond
            arcsec10   to 1/10 of an arcsecond
            arcsec100  to 1/100 of an arcsecond
            arcsec1000 to 1/1000 of an arcsecond
            arcmin     to an arcminute
            -6         ±0.000001° (default)
            -5         ±0.00001°
            -4         ±0.0001°
            -3         ±0.001°
            -2         ±0.01°
            -1         ±0.1°
            0          ±1°
            1          ±10°

        Returns a structured globecoordinate value or None.
        """

        pattern = re.compile(
            r"""^\@
            \s*(?P<latitude>[+-]?[0-9.]+)
            \s*/\s*(?P<longitude>[+-]?[0-9.]+)
            (?:\s*/\s*G(?P<custom_globe_qid>\d+))?   # Optional custom globe QID
            (?:
            \s*/\s*(?P<precision>(arcsec(10{0,3})?|arcmin|-[1-6]|0|1))     # Optional precision
            )?$
            """,
            re.VERBOSE,
        )

        match = pattern.match(v)

        if match:
            latitude = float(match.group("latitude"))
            longitude = float(match.group("longitude"))
            custom_globe_qid = match.group("custom_globe_qid")
            precision = {
                    "arcsec":     0.000277777777778,
                    "arcsec10":   0.000027777777778,
                    "arcsec100":  0.000002777777778,
                    "arcsec1000": 0.000000277777778,
                    "arcmin":     0.016666666666667,
                    "-6": 0.000001,
                    "-5": 0.00001,
                    "-4": 0.0001,
                    "-3": 0.001,
                    "-2": 0.01 ,
                    "-1": 0.1,
                    "0": 1,
                    "1": 10,
                }.get(match.group("precision"), 0.000001)

            globe_iri = (
                f"http://www.wikidata.org/entity/Q{custom_globe_qid}"
                if custom_globe_qid
                else "http://www.wikidata.org/entity/Q2"  # Default: Earth
            )

            return {
                "type": "globecoordinate",
                "value": {
                    "latitude": latitude,
                    "longitude": longitude,
                    "precision": precision,
                    "globe": globe_iri,
                },
            }

        return None

    def parse_value_quantity(self, v):
        """
        Returns quantity data if v matches one of the following format:

        10, 10U11573, 1.2~0.3

        Returns None otherwise
        """

        def str_amount(amount):
            return f"+{amount}" if amount >= 0 else f"{amount}"

        quantity_match = re.match(r"^([\+\-]{0,1}\d+(\.\d+){0,1})(U(\d+)){0,1}$", v)
        if quantity_match:
            amount = Decimal(quantity_match.group(1))
            unit = quantity_match.group(4)
            return {
                "type": "quantity",
                "value": {
                    "amount": str_amount(amount),
                    "unit": unit if unit else "1",
                },
            }

        bounds_match = re.match(
            r"^([\+\-]{0,1}\d+(\.\d+){0,1})"
            r"\[([\+\-]{0,1}\d+(\.\d+){0,1}),\s{0,1}"
            r"([\+\-]{0,1}\d+(\.\d+){0,1})\]"
            r"(U(\d+)){0,1}$",
            v,
        )
        if bounds_match:
            value = Decimal(bounds_match.group(1))
            lowerBound = Decimal(bounds_match.group(3))
            upperBound = Decimal(bounds_match.group(5))
            unit = bounds_match.group(8)
            if lowerBound > upperBound:
                lowerBound, upperBound = upperBound, lowerBound
            return {
                "type": "quantity",
                "value": {
                    "amount": str_amount(value),
                    "lowerBound": str_amount(lowerBound),
                    "upperBound": str_amount(upperBound),
                    "unit": unit if unit else "1",
                },
            }

        quantity_error_match = re.match(
            r"^([\+\-]{0,1}\d+(\.\d+){0,1})\s*~\s*([\+\-]{0,1}\d+(\.\d+){0,1})(U(\d+)){0,1}$",
            v,
        )
        if quantity_error_match:
            value = Decimal(quantity_error_match.group(1))
            error = Decimal(quantity_error_match.group(3))
            unit = quantity_error_match.group(6)
            return {
                "type": "quantity",
                "value": {
                    "amount": str_amount(value),
                    "upperBound": str_amount(value + error),
                    "lowerBound": str_amount(value - error),
                    "unit": unit if unit else "1",
                },
            }
        return None

    def parse_value(self, v):
        """
        Try to detect if v is a valid entity id, somevalue, novalue, text, monolingual text, time, location or quantity.
        Returns None otherwise
        """
        v = v.strip()
        v = v.replace("“", '"').replace("”", '"')  # fixes weird double-quotes
        for fn in [
            self.parse_value_somevalue_novalue,
            self.parse_value_entity,
            self.parse_value_url,
            self.parse_value_commons_media_file,
            self.parse_value_external_id,
            self.parse_value_monolingualtext,
            self.parse_value_string,
            self.parse_value_time,
            self.parse_value_location,
            self.parse_value_quantity,
        ]:
            ret = fn(v)
            if ret is not None:
                return ret
        return None
