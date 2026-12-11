# Refactoring.Guru Code Smells Catalog (Language-Agnostic LSP Reference)

Canonical taxonomy from `https://refactoring.guru/refactoring/smells` (23 smells across 5 categories + Other Smells), adapted for any programming paradigm (OOP, functional, procedural, component/UI) and paired with LSP verification signals.

---

## 1. Bloaters

Code, methods/functions, types, or modules that have grown so large they are hard to understand, test, and maintain.

### 1.1 Long Method
- **Reference**: `https://refactoring.guru/smells/long-method`
- **Symptoms**: A function, method, or UI build method contains too many lines, mixes multiple levels of abstraction, has deep nesting, or requires section comments to explain phases.
- **LSP Detection**:
  - `lsp_file_metrics_scan` (`longest_callables`) and `lsp_document_symbols` (`span_lines`).
  - Rule of thumb (adapt to language idioms): flag functions/methods >40–60 lines of non-trivial logic (or >80–120 lines for declarative UI builders/tests when nesting & branching are high).
  - Verify with `read_file` for multiple distinct responsibilities, temporary variables, and deep control flow.
- **Treatments**: Extract Method, Replace Temp with Query, Introduce Parameter Object, Preserve Whole Object, Replace Method with Method Object, Decompose Conditional.
- **When to Ignore**: Linear, crystal-clear orchestration tables, declarative schemas/routes, or hot performance loops where splitting obscures flow or adds measurable overhead.

### 1.2 Large Class
- **Reference**: `https://refactoring.guru/smells/large-class`
- **Symptoms**: A class, struct+impl, module, or controller accumulates too many fields, methods, or responsibilities ("God Object" / "God Module"). Often exhibits prefixes/suffixes grouping unrelated fields or methods.
- **LSP Detection**:
  - `lsp_file_metrics_scan` (`largest_types`) and `lsp_document_symbols` (`span_lines`, `method_count`, `field_count`).
  - Check cohesion: use `lsp_references` on fields to see if subsets of fields are only touched by disjoint subsets of methods (strong signal for Extract Class).
- **Treatments**: Extract Class, Extract Subclass, Extract Interface, Duplicate Observed Data.
- **When to Ignore**: Generated files, single-responsibility state machines/parsers with cohesive tables, or facade/registry types whose sole job is wiring.

### 1.3 Primitive Obsession
- **Reference**: `https://refactoring.guru/smells/primitive-obsession`
- **Symptoms**: Using raw primitives (`string`, `int`, `float`, `bool`, raw maps/arrays) instead of small domain value types (e.g., currency, email, date range, coordinates, IDs), type-code constants/magic numbers for behavior, or stringly-typed keys for structured records.
- **LSP Detection**:
  - `lsp_hover` on parameters, fields, and return types to inspect inferred types.
  - `lsp_references` on magic constants/enum-like string literals repeated across conditionals or validation logic.
- **Treatments**: Replace Data Value with Object, Replace Type Code with Class / Subclasses / State-Strategy, Introduce Parameter Object, Replace Array with Object.
- **When to Ignore**: Simple local variables or boundary DTOs where wrapping a primitive adds ceremony without invariant enforcement or clarity.

### 1.4 Long Parameter List
- **Reference**: `https://refactoring.guru/smells/long-parameter-list`
- **Symptoms**: A function, method, or constructor takes more than ~3–4 parameters (or long chains of boolean flags), making call sites cryptic and brittle.
- **LSP Detection**:
  - `lsp_document_symbols` + `lsp_hover` on callable declarations to inspect full signatures.
  - `lsp_references` on the callable to see how noisy call sites look (especially positional boolean/primitive flags).
- **Treatments**: Replace Parameter with Method Call, Preserve Whole Object, Introduce Parameter Object / Options Struct.
- **When to Ignore**: Named-parameter builders/widgets (e.g., Dart/Flutter widgets, Python/Kotlin/Swift named config constructors) when parameters are well-named, optional, and cohesive — unless the list still reflects a bloated component doing too much.

### 1.5 Data Clumps
- **Reference**: `https://refactoring.guru/smells/data-clumps`
- **Symptoms**: The same group of 3+ variables/parameters/fields (e.g., `host, port, username, password` or `startDate, endDate, timezone` or `x, y, width, height`) repeatedly appears together across multiple signatures or types.
- **LSP Detection**:
  - `lsp_document_symbols` + `lsp_hover` across related callables and types.
  - `lsp_workspace_symbols` to find sibling functions/types carrying the same parameter/field cluster.
  - Quick litmus test: if deleting one value makes the others meaningless, they belong in one object/struct.
- **Treatments**: Extract Class, Introduce Parameter Object, Preserve Whole Object.
- **When to Ignore**: Passing an entire bulky parent object solely to shorten a signature when it would introduce unwanted coupling between layers.

---

## 2. Object-Orientation Abusers

Incomplete, awkward, or misapplied abstraction/polymorphism patterns (applies equally to trait/protocol/interface/union dispatch in non-classic-OOP languages).

### 2.1 Switch Statements
- **Reference**: `https://refactoring.guru/smells/switch-statements`
- **Symptoms**: Complex `switch`/`match` statements or long `if / else if` chains branching on a type code, enum tag, or runtime type (`instanceof` / `is` / `typeof`) — especially when the **same** dispatch is duplicated in multiple places.
- **LSP Detection**:
  - `lsp_references` on an enum, type-code constant, or discriminator field to find every place switching on it across the codebase.
  - `lsp_document_symbols` + `read_file` to confirm repeated branching logic.
- **Treatments**: Replace Conditional with Polymorphism, Replace Type Code with Subclasses / State / Strategy, Replace Parameter with Explicit Methods, Introduce Null Object.
- **When to Ignore**: Single-location factory/deserializer switches, exhaustive algebraic data type (ADT) pattern matching (e.g., Rust `match`, Dart sealed classes, TS discriminated unions) when each variant is concise and non-duplicated.

### 2.2 Temporary Field
- **Reference**: `https://refactoring.guru/smells/temporary-field`
- **Symptoms**: An instance field is only populated and meaningful during specific operations or edge cases and sits `null`/empty/stale the rest of the object's lifetime.
- **LSP Detection**:
  - `lsp_references` on nullable/mutable fields inside a class/struct: if a field is only read/written by 1–2 methods out of many, it is a strong Temporary Field candidate.
- **Treatments**: Extract Class (move the field and the methods using it together), Replace Method with Method Object, Introduce Null Object.
- **When to Ignore**: Explicit lazy-cached memoization fields or framework lifecycle fields (`initState`/`dispose` handles) that have clear, documented lifecycle contracts.

### 2.3 Refused Bequest
- **Reference**: `https://refactoring.guru/smells/refused-bequest`
- **Symptoms**: A subclass inherits methods or fields from a superclass that it does not want or need — leaving them unused, overriding them with no-ops, or throwing `UnsupportedOperationException`/`UnimplementedError`.
- **LSP Detection**:
  - `lsp_type_hierarchy` (`supertypes` / `subtypes`) + `lsp_definition(kind="implementation")` to map inheritance hierarchies.
  - Inspect overridden methods via `read_file` and check inherited member usage via `lsp_references`.
- **Treatments**: Replace Inheritance with Delegation, Extract Superclass, Push Down Method/Field.
- **When to Ignore**: Framework adapter/visitor base classes intentionally designed with empty default hook methods for subclasses to override selectively.

### 2.4 Alternative Classes with Different Interfaces
- **Reference**: `https://refactoring.guru/smells/alternative-classes-with-different-interfaces`
- **Symptoms**: Two or more classes/modules perform essentially identical or overlapping jobs, but expose incompatible method names, parameter orders, or return conventions.
- **LSP Detection**:
  - `lsp_workspace_symbols` to find similarly themed types/modules (e.g., `*Client`, `*Parser`, `*Store`, `*Formatter`, `*Service`).
  - `lsp_document_symbols` + `lsp_hover` to compare their public APIs side by side.
- **Treatments**: Rename Method, Move Method, Add Parameter, Parameterize Method, Extract Superclass / common Interface, Delete redundant class.
- **When to Ignore**: Third-party library classes you cannot modify (wrap with Adapter only if you need uniform interchangeability).

---

## 3. Change Preventers

Structural tangles where a single conceptual change forces edits in many unrelated places.

### 3.1 Divergent Change
- **Reference**: `https://refactoring.guru/smells/divergent-change`
- **Symptoms**: One class or module must be edited repeatedly for **different, unrelated reasons** (e.g., changing the database schema, changing the UI layout, and changing auth rules all force edits to the same class). Violates Single Responsibility Principle.
- **LSP Detection**:
  - `lsp_document_symbols` + `lsp_call_hierarchy(direction="outgoing")` to see if one type fans out across unrelated domains (persistence, networking, UI, formatting, business rules).
  - Cross-check with read-only git history (`git log --oneline -n 20 -- <file>`) to verify unrelated commit themes hitting the same file.
- **Treatments**: Extract Class, Extract Superclass / Subclass.
- **When to Ignore**: Genuine application composition roots / entrypoint wiring modules whose explicit role is assembling subsystems.

### 3.2 Shotgun Surgery
- **Reference**: `https://refactoring.guru/smells/shotgun-surgery`
- **Symptoms**: Making one small conceptual change requires making many tiny edits scattered across many different classes/files. (Inverse of Divergent Change.)
- **LSP Detection**:
  - `lsp_references` on a shared field, enum variant, config key, or contract method showing high `distinct_file_count` with scattered parallel logic.
  - `lsp_call_hierarchy(direction="incoming")` showing widespread repetitive caller-side logic.
  - Cross-check with read-only git history (`git log --stat -n 20`) to spot small feature commits touching 6+ tightly coupled files in lockstep.
- **Treatments**: Move Method, Move Field, Inline Class (consolidate over-fragmented responsibilities).
- **When to Ignore**: Intentional cross-cutting seams like localization `.arb`/i18n bundles, schema migrations, or public API renames across consumers.

### 3.3 Parallel Inheritance Hierarchies
- **Reference**: `https://refactoring.guru/smells/parallel-inheritance-hierarchies`
- **Symptoms**: Every time you create a subclass in hierarchy A (e.g., `FooHandler`, `BarHandler`), you must create a matching subclass in hierarchy B (e.g., `FooValidator`, `BarValidator` or `FooRenderer`, `BarRenderer`).
- **LSP Detection**:
  - `lsp_type_hierarchy` on base classes/interfaces to list all subtypes and compare naming prefixes/structures across hierarchies.
  - `lsp_workspace_symbols` to find mirrored class prefixes.
- **Treatments**: Move Method, Move Field (make instances of one hierarchy refer to instances of the other, collapsing one hierarchy).
- **When to Ignore**: Deliberate architectural separation (e.g., Domain Model vs. UI ViewModel/Presenter or Visitor pattern) where mixing presentation into domain models would create worse coupling.

---

## 4. Dispensables

Pointless, redundant, or unused code whose removal makes the codebase cleaner and simpler.

### 4.1 Comments
- **Reference**: `https://refactoring.guru/smells/comments`
- **Symptoms**: Excessive comments explaining *what* convoluted code does ("deodorant" for bad naming or long methods), commented-out dead code blocks, boilerplate docstrings restating identifiers, or stale/misleading comments contradicting the implementation.
- **LSP Detection**:
  - Inspect hotspots found by `lsp_file_metrics_scan` with `read_file`; check `lsp_hover` to verify whether comments contradict actual types/behavior.
- **Treatments**: Extract Variable, Extract Method, Rename Method, Introduce Assertion, delete commented-out code.
- **When to Ignore**: Concise "why" comments explaining non-obvious invariants, platform quirks, algorithmic complexity, regulatory rules, or public library API documentation.

### 4.2 Duplicate Code
- **Reference**: `https://refactoring.guru/smells/duplicate-code`
- **Symptoms**: Two or more code fragments are identical or perform the same logic with minor variations (within a class, across sibling subclasses, or across unrelated modules).
- **LSP Detection**:
  - `lsp_workspace_symbols` and `lsp_document_symbols` to identify similarly named methods/helpers and parallel classes.
  - `lsp_call_hierarchy` to spot functions calling the exact same sequence of callees.
  - Supplement with read-only `rg` / `read_file` to verify structural duplication.
- **Treatments**: Extract Method, Pull Up Field/Method, Form Template Method, Substitute Algorithm, Extract Superclass, Extract Class, Consolidate Conditional Expression / Duplicate Conditional Fragments.
- **When to Ignore**: Accidental similarity between two distinct business domains that are likely to evolve independently (avoid premature abstraction / "Rule of Three"), or isolated test setup where clarity beats DRY.

### 4.3 Lazy Class
- **Reference**: `https://refactoring.guru/smells/lazy-class`
- **Symptoms**: A class, wrapper, or module does too little to justify its maintenance and cognitive overhead (e.g., after earlier refactorings stripped it down, or planned features never arrived).
- **LSP Detection**:
  - `lsp_file_metrics_scan` (`lazy_class_candidates`: tiny `span_lines`, very few members).
  - `lsp_references` to confirm minimal usage and `lsp_type_hierarchy` to check unnecessary 1-child subclasses.
- **Treatments**: Inline Class, Collapse Hierarchy.
- **When to Ignore**: Marker types, strongly typed value objects (preventing Primitive Obsession!), intentional extension seams in libraries, or domain exceptions.

### 4.4 Data Class
- **Reference**: `https://refactoring.guru/smells/data-class`
- **Symptoms**: A class contains only fields and crude getters/setters with no domain behavior, while *other* classes manipulate its internals heavily (often paired with Feature Envy in callers).
- **LSP Detection**:
  - `lsp_file_metrics_scan` (`data_class_candidates`: `field_count >= 3` and `method_count <= 1`).
  - `lsp_references` on the class and its fields/getters to see whether external callers repeatedly compute derived logic or mutate its fields directly.
- **Treatments**: Encapsulate Field, Encapsulate Collection, Move Method, Extract Method (move behavior onto the data owner), Remove Setting Method, Hide Method.
- **When to Ignore**: Pure immutable DTOs, serialization/API schemas, value objects, Redux/BLoC immutable state/event records, or configuration structs whose sole purpose is data transport.

### 4.5 Dead Code
- **Reference**: `https://refactoring.guru/smells/dead-code`
- **Symptoms**: Variables, parameters, fields, imports, methods, classes, or unreachable branches that are never used anywhere.
- **LSP Detection**:
  - `lsp_diagnostics` (look for `Unnecessary` tag, unused variable/import/field/element warnings).
  - `lsp_references(include_declaration=false)` returning `total_references == 0` for non-exported/private or internal symbols.
  - `lsp_call_hierarchy(direction="incoming")` returning `incoming_count == 0` for internal helpers.
- **Treatments**: Delete unused code, Inline Class, Collapse Hierarchy, Remove Parameter.
- **When to Ignore**: Public library API exports, framework entrypoints (`main`, route handlers, lifecycle hooks, DI/reflection-invoked methods, serialization hooks, CLI subcommands, test fixtures). Always verify dynamic/reflection/config invocation before flagging!

### 4.6 Speculative Generality
- **Reference**: `https://refactoring.guru/smells/speculative-generality`
- **Symptoms**: Abstract classes, interfaces with only one implementation, unused parameters, unused hooks/delegation layers, or over-engineered plugin architectures built "just in case" for hypothetical future needs.
- **LSP Detection**:
  - `lsp_type_hierarchy(direction="subtypes")` or `lsp_definition(kind="implementation")` on abstract classes/interfaces showing `0` or `1` concrete implementation (excluding test mocks if no real polymorphism is needed).
  - `lsp_references` on parameters/hooks showing unused or single-value-only arguments everywhere (or only referenced by tests).
- **Treatments**: Collapse Hierarchy, Inline Class, Inline Method, Remove Parameter, Delete unused hooks.
- **When to Ignore**: Public SDKs/frameworks/libraries intentionally exposing extension points, or single-implementation interfaces genuinely needed at an I/O boundary for dependency inversion / testability (DB, network, clock, filesystem).

---

## 5. Couplers

Smells causing excessive coupling between classes/modules, or excessive delegation masking coupling.

### 5.1 Feature Envy
- **Reference**: `https://refactoring.guru/smells/feature-envy`
- **Symptoms**: A method accesses the fields, getters, or methods of *another* object far more frequently than its own object's state.
- **LSP Detection**:
  - `lsp_call_hierarchy(direction="outgoing")` on a method: observe that most outgoing calls target a single foreign type rather than `self`/`this`.
  - `lsp_definition` / `lsp_hover` on accessed properties inside the method to confirm foreign ownership.
- **Treatments**: Move Method, Extract Method (then Move Method), Move Field.
- **When to Ignore**: Intentional behavioral separation patterns like Strategy, Visitor, Serializer/Formatter, or UI Renderers that deliberately keep presentation/algorithms separate from domain data.

### 5.2 Inappropriate Intimacy
- **Reference**: `https://refactoring.guru/smells/inappropriate-intimacy`
- **Symptoms**: Two classes/modules are excessively intertwined — accessing each other's internal/private state, maintaining bidirectional circular references, or subclasses peeking deeply into superclass internals.
- **LSP Detection**:
  - `lsp_references` and `lsp_call_hierarchy` revealing bidirectional call/reference loops between two types/files (`A -> B` and `B -> A`) or heavy access to internal/package-private fields.
- **Treatments**: Move Method, Move Field, Extract Class, Change Bidirectional Association to Unidirectional, Replace Delegation with Inheritance (or vice versa), Hide Delegate.
- **When to Ignore**: Tightly paired language constructs like an object and its dedicated Iterator/Builder/State (e.g., Flutter `StatefulWidget` + `State`), or package-private test helpers.

### 5.3 Message Chains
- **Reference**: `https://refactoring.guru/smells/message-chains`
- **Symptoms**: Deep navigation trains like `a.getB().getC().getD().doWork()` (Law of Demeter violation), coupling the caller to the internal object graph structure.
- **LSP Detection**:
  - `lsp_hover` and `lsp_definition(kind="type_definition")` on intermediate segments of chained accesses to verify traversal across **distinct** intermediate domain types (not a fluent builder returning `Self`).
- **Treatments**: Hide Delegate, Extract Method, Move Method.
- **When to Ignore**: Fluent APIs, query builders, stream/collection pipelines (`list.filter(...).map(...).join(...)`), or immutable config builders where chaining returns the same abstraction/pipeline type.

### 5.4 Middle Man
- **Reference**: `https://refactoring.guru/smells/middle-man`
- **Symptoms**: A class/wrapper performs almost no real work of its own; the majority of its methods simply forward calls one-to-one to another class.
- **LSP Detection**:
  - `lsp_document_symbols` + `lsp_call_hierarchy(direction="outgoing")`: most methods are 1–3 lines and each delegates directly to a single wrapped target object.
- **Treatments**: Remove Middle Man, Inline Method, Replace Delegation with Inheritance.
- **When to Ignore**: Intentional Proxy, Facade, Adapter, Decorator, Security/Auth boundary, or Anti-Corruption Layer isolating third-party dependencies.

---

## 6. Other Smells

### 6.1 Incomplete Library Class
- **Reference**: `https://refactoring.guru/smells/incomplete-library-class`
- **Symptoms**: A third-party or standard library class lacks needed helper behavior, leading callers to repeat workarounds, utility hacks, or ad-hoc conversions across the codebase.
- **LSP Detection**:
  - `lsp_definition` confirming the type originates outside the workspace (SDK/vendor/package cache).
  - `lsp_references` showing repeated boilerplate/workarounds around calls to that external library type across multiple files.
- **Treatments**: Introduce Foreign Method (or language-native extension methods / traits / helper wrapper), Introduce Local Extension (subclass or wrapper).
- **When to Ignore**: One-off minor glue code where adding an extension/wrapper would obscure standard library usage more than it helps.
