package ru.ravuna.studio;

final class Edits {
    static final String[] NAMES = {"Исходный", "Тёплый", "Кино", "Плёнка", "Ч/б"};
    // Exposure, contrast, saturation, warmth
    private static final int[][] SETS = {
        {0,0,0,0}, {6,5,10,26}, {-3,18,-15,-16}, {7,-12,-20,12}, {2,14,-100,0}
    };
    static int[] preset(int n) { return SETS[n].clone(); }

    static int size(int edge, int longest) {
        return Math.max(1, (int)Math.round(edge * Math.min(1.0, 3072.0 / longest)));
    }

    static float[] matrix(int[] values) {
        float gain = 1 + values[1] / 120f;
        float offset = (1 - gain) * 127.5f + values[0] * 1.15f;
        float sat = 1 + values[2] / 100f;
        float warmth = values[3] * .62f;
        float[] luma = {.2126f, .7152f, .0722f};
        float[] m = new float[20];
        for (int i = 0; i < 3; i++) {
            for (int j = 0; j < 3; j++) {
                m[i*5+j] = gain * ((i == j ? sat : 0) + (1-sat)*luma[j]);
            }
            m[i*5+4] = offset + (1-i)*warmth;
        }
        m[18] = 1;
        return m;
    }
}
