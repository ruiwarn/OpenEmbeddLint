static int classify(int value) {
    int result = 1;
    if (value < 0) {
        result = -1;
    } else if (value == 0) {
        result = 0;
    } else {
        result = 1;
    }
    return result;
}

int main(int argc, char** argv) {
    (void)argv;
    return classify(argc - 1);
}
