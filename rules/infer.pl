%% Activation and obligation inference for the metacognitive-autonomy runner.
%% Reviewed finite rules over typed facts. Input is one JSON object on stdin:
%%   {mode, methods:[{id, required_modes, activation_rule_id, dependencies, checks:[{id}]}],
%%    facts:[{id, rule, value}], priorities:[[higher, lower]]}
%% Output is one JSON object: {matrix, obligations, order, outranks, priority_cycles}.
%% Nothing in the input is ever read as Prolog source.
:- use_module(library(http/json)).
:- initialization(main, main).

mode_inheritance("DEVELOPMENT", "ANALYSIS").
mode_inheritance("ANALYSIS", "RESEARCH").
inherits(Mode, Mode).
inherits(Mode, Parent) :- mode_inheritance(Mode, X), inherits(X, Parent).

%% A method is a floor for every mode that inherits the mode it is required for.
floor(Mode, M) :- member(F, M.required_modes), inherits(Mode, F), !.

with_value(Facts, Rule, Value, Ids) :-
    findall(Id, (member(F, Facts), F.rule == Rule, F.value == Value, Id = F.id), Ids).

%% Methods whose work the run needs: floors, positively activated methods and,
%% transitively, every dependency of a needed method. Unknown premises add nothing.
needed(Mode, _, Methods, Id) :- member(M, Methods), Id = M.id, floor(Mode, M).
needed(_, Facts, Methods, Id) :-
    member(M, Methods), Id = M.id,
    with_value(Facts, M.activation_rule_id, "TRUE", [_|_]).
needed(Mode, Facts, Methods, Id) :-
    needed(Mode, Facts, Methods, Parent),
    member(M, Methods), M.id == Parent,
    member(Id, M.dependencies).
:- table needed/4.

%% A known negative needs a positive fact; absence of a positive fact is never FALSE.
disposition(Mode, _, _, M, "ACTIVE", "mode-floor", []) :- floor(Mode, M), !.
disposition(_, Facts, _, M, "ACTIVE", Rule, Ids) :-
    Rule = M.activation_rule_id, with_value(Facts, Rule, "TRUE", Ids), Ids \= [], !.
disposition(Mode, Facts, Methods, M, "ACTIVE", "required-dependency", []) :-
    needed(Mode, Facts, Methods, M.id), !.
%% A floor method of another mode is out of scope: the mode is known, not an unknown premise.
disposition(Mode, _, _, M, "NOT_APPLICABLE", "mode-floor", []) :-
    M.activation_rule_id == "mode-floor", \+ floor(Mode, M), !.
disposition(_, Facts, _, M, "NOT_APPLICABLE", Rule, Ids) :-
    Rule = M.activation_rule_id, with_value(Facts, Rule, "FALSE", Ids), Ids \= [], !.
disposition(_, Facts, _, M, "PENDING_CHECK", Rule, Ids) :-
    Rule = M.activation_rule_id,
    findall(Id, (member(F, Facts), F.rule == Rule, Id = F.id), Ids).

matrix(Mode, Facts, Methods, M, Row) :-
    disposition(Mode, Facts, Methods, M, State, Rule, Premises),
    Row = _{method:M.id, disposition:State, rule:Rule, premises:Premises}.

obligation(Row, M, O) :-
    Row.disposition == "ACTIVE", M.id == Row.method,
    member(C, M.checks),
    O = _{method:M.id, check:C.id, rule:Row.rule, premises:Row.premises}.

deps_met(Id, Active, Methods, Done) :-
    member(M, Methods), M.id == Id,
    forall((member(D, M.dependencies), member(D, Active)), member(D, Done)).

%% Dependency order among active methods; ties break on the stable method ID.
schedule([], _, _, _, []).
schedule(Active, Methods, Done, [Id|Rest]) :-
    findall(Id, (member(Id, Active), deps_met(Id, Active, Methods, Done)), Ready),
    Ready \= [],
    sort(Ready, [Id|_]),
    select(Id, Active, Remaining),
    schedule(Remaining, Methods, [Id|Done], Rest).
schedule(Active, _, _, Active) :- sort(Active, Active).

%% Priority comparisons stated in the contract; incomparable rows stay incomparable.
:- table outranks/3.
outranks(Pairs, Higher, Lower) :- member([Higher, Lower], Pairs).
outranks(Pairs, Higher, Lower) :-
    member([Higher, Middle], Pairs),
    outranks(Pairs, Middle, Lower).

% Compare checked closed intervals. Overlap is unknown rather than satisfaction.
verdict([Op, [L, H], [A, B]], State) :-
    ( Op == "le" -> (H =< A -> State = yes ; L > B -> State = no ; State = unknown)
    ; Op == "lt" -> (H < A -> State = yes ; L >= B -> State = no ; State = unknown)
    ; Op == "ge" -> verdict(["le", [A, B], [L, H]], State)
    ; Op == "gt" -> verdict(["lt", [A, B], [L, H]], State)
    ; Op == "eq" -> (L =:= H, H =:= A, A =:= B -> State = yes
                   ; (H < A ; B < L) -> State = no ; State = unknown)
    ).
verdict(null, unknown).

feasibility(Constraints, State) :-
    maplist(verdict, Constraints, Results),
    ( memberchk(no, Results) -> State = "EXCLUDED"
    ; memberchk(unknown, Results) -> State = "UNCONFIRMED"
    ; State = "FEASIBLE"
    ).

not_worse([X, Y, U], [A, B, U]) :-
    !, (Y =< A ; X =:= A, Y =:= B).
strictly_better([_, Y, U], [A, _, U]) :- Y < A.

dominates(Better, Worse) :-
    maplist(not_worse, Better.metrics, Worse.metrics),
    once((nth1(I, Better.metrics, X), nth1(I, Worse.metrics, Y), strictly_better(X, Y))).

solve(Options, Result) :-
    findall(Row, (
        member(O, Options), feasibility(O.constraints, State),
        Row = _{id:O.id, state:State}
    ), Verdicts),
    findall(O, (member(O, Options), feasibility(O.constraints, "FEASIBLE")), Feasible),
    findall(Id,
        (member(O, Feasible), Id = O.id, \+ (member(B, Feasible), dominates(B, O))),
        Frontier),
    Result = _{verdicts:Verdicts, frontier:Frontier}.

main :-
    json_read_dict(current_input, Input),
    ( get_dict(options, Input, Options) -> solve(Options, Result)
    ; derive(Input, Result)
    ),
    json_write_dict(current_output, Result, [width(0)]), nl.

derive(Input, Result) :-
    Mode = Input.mode, Methods = Input.methods, Facts = Input.facts,
    Pairs = Input.priorities,
    maplist(matrix(Mode, Facts, Methods), Methods, Matrix),
    findall(O, (member(Row, Matrix), member(M, Methods), obligation(Row, M, O)), Obligations),
    findall(Id, (member(Row, Matrix), Row.disposition == "ACTIVE", Id = Row.method), Active),
    sort(Active, ActiveSorted),
    schedule(ActiveSorted, Methods, [], Order),
    findall([H, L], outranks(Pairs, H, L), Outranks),
    sort(Outranks, OutranksSorted),
    findall(X, member([X, X], OutranksSorted), Cycles),
    sort(Cycles, CyclesSorted),
    Result = _{matrix:Matrix, obligations:Obligations, order:Order,
               outranks:OutranksSorted, priority_cycles:CyclesSorted}.
