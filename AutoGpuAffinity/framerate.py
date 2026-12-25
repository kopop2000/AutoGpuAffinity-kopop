import math


class Fps:
    """Frame-time statistics with defensive handling of incomplete PresentMon CSVs."""

    def __init__(self, frametimes: list[float]) -> None:
        valid_frametimes: list[float] = []
        for value in frametimes:
            try:
                frametime = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(frametime) and frametime > 0:
                valid_frametimes.append(frametime)
        if not valid_frametimes:
            raise ValueError("at least one finite, positive frametime is required")
        self.sorted_frametimes = sorted(valid_frametimes, reverse=True)
        self.length = len(self.sorted_frametimes)
        self.total = sum(self.sorted_frametimes)
        self.mean = 1000.0 / (self.total / self.length)

    @staticmethod
    def _validate_percentage(value: float) -> float:
        try:
            percentage = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("percentage must be a number in the range (0, 100]") from exc
        if not math.isfinite(percentage) or not 0 < percentage <= 100:
            raise ValueError("percentage must be in the range (0, 100]")
        return percentage

    def lows(self, value: float) -> float:
        """Return mean FPS over the slowest value-percent of frame samples."""
        percentage = self._validate_percentage(value)
        sample_count = max(1, math.ceil(percentage / 100.0 * self.length))
        slowest_fps = (1000.0 / frametime for frametime in self.sorted_frametimes[:sample_count])
        return sum(slowest_fps) / sample_count

    def percentile(self, value: float) -> float:
        """Return the low-FPS-tail percentile; 1 means the slowest 1% tail."""
        percentage = self._validate_percentage(value)
        rank = max(1, math.ceil(percentage / 100.0 * self.length))
        return 1000.0 / self.sorted_frametimes[rank - 1]

    def stdev(self) -> float:
        if self.length < 2:
            return 0.0
        fps_values = [1000.0 / frametime for frametime in self.sorted_frametimes]
        mean = sum(fps_values) / self.length
        squared_deviations = sum((fps - mean) ** 2 for fps in fps_values)
        return math.sqrt(squared_deviations / (self.length - 1))

    def maximum(self) -> float:
        return 1000.0 / self.sorted_frametimes[-1]

    def minimum(self) -> float:
        return 1000.0 / self.sorted_frametimes[0]

    def average(self) -> float:
        return self.mean
