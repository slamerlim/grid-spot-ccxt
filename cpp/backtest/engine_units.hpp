#pragma once
#include "sweep_units.hpp"
#include <charconv>
#include <concepts>
#include <ostream>

namespace grid {
// Currency coefficients use the existing bounded exact integer implementation.
// The checked narrowing conversion exists for archived int64 replay interfaces.
class Units {
public:
    Units() = default;
    template<std::integral T> Units(T value) : value_(std::to_string(value)) {}
    explicit Units(sweep::units::Integer value) : value_(std::move(value)) {}
    explicit Units(std::string_view text) : value_(text) {}
    [[nodiscard]] std::string str() const { return value_.str(); }
    [[nodiscard]] Rational rational() const { return sweep::units::Scale().decode(value_); }
    [[nodiscard]] static Units exact(const Rational& value, const Rational& quantum) {
        return Units(sweep::units::Integer::from_rational_integer(value / quantum));
    }
    operator std::int64_t() const {
        const auto text = str(); std::int64_t out = 0;
        const auto result = std::from_chars(text.data(), text.data()+text.size(), out);
        if (result.ec != std::errc{} || result.ptr != text.data()+text.size())
            throw Error("wide currency coefficient cannot enter an archived int64 interface");
        return out;
    }
    friend Units operator+(const Units& a, const Units& b) { return Units(a.value_+b.value_); }
    friend Units operator-(const Units& a, const Units& b) { return Units(a.value_-b.value_); }
    template<std::integral T> friend Units operator+(const Units& a, T b) { return a+Units(b); }
    template<std::integral T> friend Units operator-(const Units& a, T b) { return a-Units(b); }
    Units& operator++() { value_ += sweep::units::Integer(1); return *this; }
    friend bool operator==(const Units& a, const Units& b) { return a.value_ == b.value_; }
    friend bool operator<(const Units& a, const Units& b) { return a.value_ < b.value_; }
    friend bool operator>(const Units& a, const Units& b) { return b < a; }
    friend bool operator<=(const Units& a, const Units& b) { return !(b < a); }
    friend bool operator>=(const Units& a, const Units& b) { return !(a < b); }
    template<std::integral T> friend bool operator==(const Units& a, T b) { return a == Units(b); }
    template<std::integral T> friend bool operator<(const Units& a, T b) { return a < Units(b); }
    template<std::integral T> friend bool operator>(const Units& a, T b) { return a > Units(b); }
    template<std::integral T> friend bool operator<=(const Units& a, T b) { return a <= Units(b); }
    template<std::integral T> friend bool operator>=(const Units& a, T b) { return a >= Units(b); }
    template<std::integral T> friend bool operator<(T a, const Units& b) { return Units(a) < b; }
    template<std::integral T> friend bool operator>(T a, const Units& b) { return Units(a) > b; }
    template<std::integral T> friend bool operator<=(T a, const Units& b) { return Units(a) <= b; }
    template<std::integral T> friend bool operator>=(T a, const Units& b) { return Units(a) >= b; }
    friend std::ostream& operator<<(std::ostream& out, const Units& v) { return out << v.str(); }
private:
    sweep::units::Integer value_;
};
inline Units checked_add(const Units& a, const Units& b) { return a+b; }
inline Units checked_sub(const Units& a, const Units& b) { return a-b; }
template<class A, class B> requires ((std::same_as<A, Units> && std::integral<B>) ||
                                   (std::integral<A> && std::same_as<B, Units>))
Units checked_add(const A& a, const B& b) { return Units(a)+Units(b); }
template<class A, class B> requires ((std::same_as<A, Units> && std::integral<B>) ||
                                   (std::integral<A> && std::same_as<B, Units>))
Units checked_sub(const A& a, const B& b) { return Units(a)-Units(b); }
inline Rational::Rational(const Units& value) : Rational(value.rational()) {}
} // namespace grid
