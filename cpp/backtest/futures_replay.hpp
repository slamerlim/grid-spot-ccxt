#pragma once

#include <iosfwd>
#include <string>

namespace grid::futures {
void replay(const std::string& manifest_path, std::ostream& output);
void replay(const std::string& manifest_path, const std::string& plan_path, std::ostream& output);
}
