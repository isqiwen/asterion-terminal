#include "operators.hpp"

PYBIND11_MODULE(asterion_operators, module)
{
    asterion::register_operators(module);
}
