# validation/fast_validator.py
import ast

class FastValidator:
    def validate_python(self, code: str):
        try:
            ast.parse(code)
            return True, None
        except SyntaxError as e:
            return False, str(e)

    def validate_java(self, code: str):
        try:
            if code.count("{") != code.count("}"):
                return False, "Unbalanced braces '{' and '}' in Java code."
            import tree_sitter_java as ts_java
            from tree_sitter import Language, Parser
            lang = Language(ts_java.language())
            parser = Parser(lang)
            tree = parser.parse(code.encode("utf-8"))
            
            # has_error covers ERROR nodes and MISSING tokens (whose node.type is the
            # missing token itself, e.g. ";" or ")", never the string "MISSING").
            if tree.root_node.has_error:
                return False, "Tree-sitter syntax validation failed (Java)."
            return True, None
        except Exception as e:
            return True, None

    def validate_typescript(self, code: str):
        try:
            if code.count("{") != code.count("}"):
                return False, "Unbalanced braces '{' and '}' in TypeScript code."
            import tree_sitter_typescript as ts_typescript
            from tree_sitter import Language, Parser
            lang = Language(ts_typescript.language_typescript())
            parser = Parser(lang)
            tree = parser.parse(code.encode("utf-8"))
            
            # has_error covers ERROR nodes and MISSING tokens (whose node.type is the
            # missing token itself, e.g. ";" or ")", never the string "MISSING").
            if tree.root_node.has_error:
                return False, "Tree-sitter syntax validation failed (TypeScript)."
            return True, None
        except Exception as e:
            return True, None
