#define EMPTY
#define FUNCTION_LIKE(x) ((x) + 1)
#define ONE 1
#define HEX 0x10
#define OCTAL 010
#define SUFFIX 64u
#define LONG_SUFFIX 0x7fffffffULL
#define NEGATIVE -1
#define POSITIVE +2
#define INVERT ~0
#define PARENS (ONE + 2)
#define ARITHMETIC (3 * 4 - 10 / 3 + 7 % 3)
#define NEGATIVE_DIVIDE (-7 / 2)
#define NEGATIVE_MODULO (-7 % 2)
#define SHIFTS ((1 << 4) >> 2)
#define BITS ((HEX | ONE) & ~OCTAL ^ 2)
#define CAST ((unsigned)1)
#define UNKNOWN (ONE + MISSING)
#define FLOAT 1.5
#define STRING "s"
#define DIVIDE_BY_ZERO (1 / 0)
#define SYNTAX 1 +
#define CALL_LIKE ONE (2)
#define COMPARE (1 < 2)

int a;
