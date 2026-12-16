// Streaming exact peaks of two independent books. ABI uses little-endian pairs
// of uint64 limbs. Return 1 on sum overflow so the caller can use arbitrary integers.
#include <cstddef>
#include <cstdint>
#include <limits>

extern "C" int grid_joint_peaks(const std::uint32_t* ta, const std::uint64_t* va, std::size_t na,
    const std::uint32_t* tb, const std::uint64_t* vb, std::size_t nb,
    const std::uint32_t* edges, std::size_t months, std::uint64_t* out) {
    using Wide = __uint128_t;
    auto value = [](const std::uint64_t* p) { return static_cast<Wide>(p[1]) << 64 | p[0]; };
    std::size_t a=0, b=0;
    Wide x=0,y=0;
    constexpr auto last=std::numeric_limits<std::uint32_t>::max();
    for (std::size_t m=0; m<months; ++m) {
        Wide peak=x+y;
        while (a<na || b<nb) {
            auto t1=a<na ? ta[a] : last;
            auto t2=b<nb ? tb[b] : last;
            auto t=t1<t2 ? t1:t2;
            if (t>=edges[m+1]) break;
            if (t<edges[m]) return 2;
            if (t1==t) x=value(va+2*a++);
            if (t2==t) y=value(vb+2*b++);
            Wide together=x+y;
            if (together<x) return 1;
            if (together>peak) peak=together;
        }
        out[2*m]=static_cast<std::uint64_t>(peak);
        out[2*m+1]=static_cast<std::uint64_t>(peak>>64);
    }
    return (a==na && b==nb) ? 0 : 2;
}
