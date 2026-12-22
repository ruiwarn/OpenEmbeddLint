#include <array>
#include <numeric>

namespace {
constexpr int kItemCount = 3;
constexpr int kSecond = 2;
constexpr int kThird = 3;
constexpr int kExpectedSum = 6;
}  // namespace

int main() {
    const std::array<int, kItemCount> values{1, kSecond, kThird};
    return std::accumulate(values.begin(), values.end(), 0) == kExpectedSum ? 0 : 1;
}
