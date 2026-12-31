from collections import Counter
from dataclasses import dataclass
from typing import List, Literal, Optional, Sequence

from app.services.tick_hub import TickSample


@dataclass(frozen=True)
class StrategyDecision:
    should_enter: bool
    contract_type: str
    barrier: Optional[str] = None
    reason: str = ""
    confidence: float = 0.0


class DigitFrequencyEvaluator:
    """Evaluates digit distribution and parity/over-under dominance over rolling ticks."""

    @staticmethod
    def evaluate(
        ticks: Sequence[TickSample],
        *,
        freq_mode: str = "coldest_differs",
        barrier_digit: int = 4,
        min_confidence: float = 0.55,
    ) -> StrategyDecision:
        if len(ticks) < 5:
            return StrategyDecision(False, "DIGITDIFF", reason="Insufficient tick history")

        digits = [t.digit for t in ticks]
        total = len(digits)
        counts = Counter(digits)

        if freq_mode == "coldest_differs":
            cold_digit = min(range(10), key=lambda d: (counts.get(d, 0), d))
            cold_share = counts.get(cold_digit, 0) / total
            # Avoid rate = 1 - cold_share (baseline 0.90)
            avoid_prob = round(1.0 - cold_share, 4)
            should = cold_share <= 0.12 and avoid_prob >= min_confidence
            return StrategyDecision(
                should_enter=should,
                contract_type="DIGITDIFF",
                barrier=str(cold_digit),
                reason=f"Cold digit {cold_digit} appears in {cold_share * 100:.1f}% of {total} ticks",
                confidence=avoid_prob,
            )

        if freq_mode == "hot_matches":
            hot_digit = max(range(10), key=lambda d: (counts.get(d, 0), -d))
            hot_share = counts.get(hot_digit, 0) / total
            should = hot_share >= max(0.13, min_confidence * 0.25)
            return StrategyDecision(
                should_enter=should,
                contract_type="DIGITMATCH",
                barrier=str(hot_digit),
                reason=f"Hot digit {hot_digit} hit {hot_share * 100:.1f}% across {total} ticks",
                confidence=round(hot_share, 4),
            )

        if freq_mode == "over_under_bias":
            safe_barrier = max(1, min(8, int(barrier_digit)))
            over_count = sum(1 for d in digits if d > safe_barrier)
            under_count = sum(1 for d in digits if d < safe_barrier)
            over_pct = over_count / total
            under_pct = under_count / total
            if over_pct >= under_pct:
                return StrategyDecision(
                    should_enter=over_pct >= min_confidence,
                    contract_type="DIGITOVER",
                    barrier=str(safe_barrier),
                    reason=f"Over {safe_barrier} dominance at {over_pct * 100:.1f}%",
                    confidence=round(over_pct, 4),
                )
            return StrategyDecision(
                should_enter=under_pct >= min_confidence,
                contract_type="DIGITUNDER",
                barrier=str(safe_barrier),
                reason=f"Under {safe_barrier} dominance at {under_pct * 100:.1f}%",
                confidence=round(under_pct, 4),
            )

        if freq_mode == "even_odd_bias":
            even_pct = sum(1 for d in digits if d % 2 == 0) / total
            odd_pct = 1.0 - even_pct
            if even_pct >= odd_pct:
                return StrategyDecision(
                    should_enter=even_pct >= min_confidence,
                    contract_type="DIGITEVEN",
                    reason=f"Even parity dominance at {even_pct * 100:.1f}%",
                    confidence=round(even_pct, 4),
                )
            return StrategyDecision(
                should_enter=odd_pct >= min_confidence,
                contract_type="DIGITODD",
                reason=f"Odd parity dominance at {odd_pct * 100:.1f}%",
                confidence=round(odd_pct, 4),
            )

        return StrategyDecision(False, "DIGITDIFF", reason=f"Unknown freq_mode '{freq_mode}'")


class PatternVaultEvaluator:
    """Evaluates custom user E/O, O/U, R/F sequences and Zigzag / Roll-Streak triggers."""

    @staticmethod
    def encode_ticks(ticks: Sequence[TickSample], alphabet: Literal["EO", "RF", "OU"] = "EO", pivot: int = 4) -> List[str]:
        if alphabet == "EO":
            return ["E" if t.digit % 2 == 0 else "O" for t in ticks]
        if alphabet == "OU":
            return ["O" if t.digit > pivot else "U" for t in ticks]
        tokens: List[str] = []
        for idx in range(1, len(ticks)):
            tokens.append("R" if ticks[idx].quote >= ticks[idx - 1].quote else "F")
        return tokens

    @classmethod
    def match_sequence(
        cls,
        ticks: Sequence[TickSample],
        *,
        pattern_tokens: Sequence[str],
        action_contract: str,
        alphabet: Literal["EO", "RF", "OU"] = "EO",
        barrier: Optional[str] = None,
    ) -> StrategyDecision:
        if not pattern_tokens:
            return StrategyDecision(False, action_contract, barrier, reason="Empty pattern")
        encoded = cls.encode_ticks(ticks, alphabet=alphabet)
        n = len(pattern_tokens)
        if len(encoded) < n:
            return StrategyDecision(False, action_contract, barrier, reason="Waiting for enough ticks")
        expected = [tok.upper() for tok in pattern_tokens]
        tail = encoded[-n:]
        matched = tail == expected
        return StrategyDecision(
            should_enter=matched,
            contract_type=action_contract,
            barrier=barrier,
            reason=f"Pattern {','.join(expected)} {'matched' if matched else 'pending'} (saw {','.join(tail)})",
            confidence=0.72 if matched else 0.0,
        )

    @classmethod
    def match_zigzag(
        cls,
        ticks: Sequence[TickSample],
        *,
        zigzag_length: int = 4,
        alphabet: Literal["EO", "RF"] = "EO",
        continue_zigzag: bool = True,
    ) -> StrategyDecision:
        encoded = cls.encode_ticks(ticks, alphabet=alphabet)
        if len(encoded) < zigzag_length:
            return StrategyDecision(False, "DIGITEVEN" if alphabet == "EO" else "CALL", reason="Warming zigzag")
        tail = encoded[-zigzag_length:]
        alternating = all(tail[i] != tail[i - 1] for i in range(1, len(tail)))
        if not alternating:
            return StrategyDecision(False, "DIGITEVEN" if alphabet == "EO" else "CALL", reason="No zigzag")

        last_tok = tail[-1]
        if alphabet == "EO":
            target_tok = ("O" if last_tok == "E" else "E") if continue_zigzag else last_tok
            ctype = "DIGITEVEN" if target_tok == "E" else "DIGITODD"
        else:
            target_tok = ("F" if last_tok == "R" else "R") if continue_zigzag else last_tok
            ctype = "CALL" if target_tok == "R" else "PUT"

        return StrategyDecision(
            should_enter=True,
            contract_type=ctype,
            reason=f"Zigzag x{zigzag_length} ({''.join(tail)}) -> {ctype}",
            confidence=0.68,
        )


class VirtualHookTracker:
    """
    Shadow-trades virtual entries until `threshold` consecutive virtual losses occur,
    protecting real/demo capital from unfavourable streaks.
    """

    def __init__(self, threshold: int = 0, back_to_virtual_on_win: bool = True) -> None:
        self.threshold = max(0, int(threshold))
        self.back_to_virtual_on_win = back_to_virtual_on_win
        self.virtual_loss_streak = 0
        self.armed_live = self.threshold == 0

    def record_virtual_outcome(self, won: bool) -> bool:
        """Record a virtual outcome and return True if live trading is now armed."""
        if self.threshold == 0:
            self.armed_live = True
            return True
        if won:
            self.virtual_loss_streak = 0
        else:
            self.virtual_loss_streak += 1
            if self.virtual_loss_streak >= self.threshold:
                self.armed_live = True
        return self.armed_live

    def record_live_outcome(self, won: bool) -> None:
        if self.threshold > 0 and won and self.back_to_virtual_on_win:
            self.virtual_loss_streak = 0
            self.armed_live = False


class StraddleCompressionEvaluator:
    """Monitors volatility compression width before firing paired CALL/PUT offset straddles."""

    @staticmethod
    def evaluate(
        ticks: Sequence[TickSample],
        *,
        offset: str = "0.25",
        window: int = 20,
        max_compression_pct: float = 0.003,
    ) -> tuple[bool, str, str, float]:
        if len(ticks) < max(5, window):
            return False, f"+{offset.lstrip('+-')}", f"-{offset.lstrip('+-')}", 0.0

        recent = ticks[-window:]
        quotes = [t.quote for t in recent]
        spot = quotes[-1]
        if spot <= 0:
            return False, f"+{offset.lstrip('+-')}", f"-{offset.lstrip('+-')}", 0.0

        width_pct = (max(quotes) - min(quotes)) / spot
        clean_off = offset.lstrip("+-")
        upper = f"+{clean_off}"
        lower = f"-{clean_off}"
        compressed = width_pct <= max_compression_pct
        return compressed, upper, lower, round(width_pct, 6)
